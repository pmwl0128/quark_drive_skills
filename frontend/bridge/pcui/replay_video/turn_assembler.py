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

_WEATHER_ABILITIES: dict[str, str] = {
    "Sun": "Drought",
    "Rain": "Drizzle",
    "Sand": "Sand Stream",
    "Snow": "Snow Warning",
}
_TERRAIN_ABILITIES: dict[str, str] = {
    "Electric": "Electric Surge",
    "Grassy": "Grassy Surge",
    "Psychic": "Psychic Surge",
    "Misty": "Misty Surge",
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


@dataclass
class RawTimelineRecord:
    timestamp: float
    kind: Literal["caption", "popup", "hud_stable", "hud_popup", "cmd_enter", "top_banner"]
    text: str = ""
    side_hint: Literal["mine", "foe"] | None = None
    slot_reading: HudSlotReading | None = None
    hud: HudSnapshot | None = None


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
        self.observed_foe_species: list[str] = []
        self.foe_nicknames: dict[str, str] = {}
        self.inferred_lead_foe: dict[str, str] = {}
        self.active_terrain: str | None = None
        self.active_weather: str | None = None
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
        self.member_status: dict[tuple[str, str], str] = {}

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
            return sr.canonical_species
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
        )
        if sp:
            sp = self._ensure_foe_in_roster(sp) or sp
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
            cands = self.dex.infer_species_from_moves(mvs, roster=self.foe_roster, exclude=bound_species)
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
            cands = self.dex.infer_species_from_moves(mvs, roster=self.foe_roster, exclude=bound_species)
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
            cands = self.dex.infer_species_from_moves(use_mvs, roster=self.foe_roster, exclude=bound_species)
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
        tr.species = species
        tr.battle_form = self.member_mega_form.get((tr.side, species), species)
        tr.mega_evolved = tr.battle_form != species
        tr.status = self.member_status.get((tr.side, species), "Healthy")
        tr.fainted = False
        if hp is not None:
            tr.hp = hp
        elif tr.side == "mine" and species in self.mine_member_hp:
            tr.hp = dict(self.mine_member_hp[species])
        elif tr.side == "foe":
            tr.hp = dict(self.foe_member_hp.get(species, {"kind": "percent", "percent": 100, "color": "green"}))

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
                                for k in ("weather", "terrain", "trickRoom"):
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
        pending_residual_heal_slots: dict[str, str] = {}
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
                    raw_name, roster=self.foe_roster or None, nicknames=self.foe_nicknames or None, min_fuzzy=0.62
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
            if current_move_name and current_move_actor_slot and not seen_boost_after_move:
                # Guard against missed 2-stat OCR on deterministic self-drop moves (e.g. Close Combat)
                if current_move_ev and not current_move_ev.get("failed") and not current_move_ev.get("missed"):
                    pass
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
                )
                if parsed_pop is None:
                    continue
                p_side = parsed_pop.side or rec.side_hint
                if parsed_pop.actor and p_side == "foe":
                    self._ensure_foe_in_roster(parsed_pop.actor)
                psl = _resolve_slot_flex(p_side, parsed_pop.actor, str(parsed_pop.extra.get("rawActor") or ""))
                if not psl:
                    continue
                pop_species = parsed_pop.actor or self.slots[psl].species
                if parsed_pop.kind == "ability_popup" and parsed_pop.ability:
                    pf_pop = self.dex.pokemon.get(pop_species) if pop_species else None
                    legal_abs: set[str] = set()
                    if pf_pop:
                        legal_abs.update(pf_pop.abilities)
                        for mf_pop in self.dex.mega_by_base.get(pf_pop.base_species, ()):
                            legal_abs.update(mf_pop.abilities)
                    emit_ab = parsed_pop.ability
                    emit_note: str | None = None
                    if legal_abs and emit_ab not in legal_abs:
                        if "Trace" in legal_abs:
                            emit_note = f"copied {emit_ab}"
                            emit_ab = "Trace"
                        else:
                            continue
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
                    # Track active terrain from entry Surge popups as well
                    for t_name, t_ab in _TERRAIN_ABILITIES.items():
                        if emit_ab == t_ab:
                            self.active_terrain = t_name
                    for w_name, w_ab in _WEATHER_ABILITIES.items():
                        if emit_ab == w_ab:
                            self.active_weather = w_name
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
                elif parsed_pop.kind == "item_popup" and parsed_pop.item:
                    key_it = (psl, parsed_pop.item)
                    if key_it not in emitted_items_turn:
                        emitted_items_turn.add(key_it)
                        is_consume = parsed_pop.item.endswith("Berry") or parsed_pop.item in (
                            "Focus Sash", "Booster Energy", "Mirror Herb", "White Herb", "Mental Herb",
                            "Weakness Policy", "Grassy Seed", "Electric Seed", "Psychic Seed", "Misty Seed",
                        )
                        events.append({
                            "type": "item_trigger",
                            "side": p_side,
                            "slot": psl,
                            "item": parsed_pop.item,
                            "action": "consume" if is_consume else "reveal",
                        })
                        # Deterministic exact heal for mine Sitrus Berry if brief pop-out animation didn't settle
                        tr_p = self.slots[psl]
                        if parsed_pop.item == "Sitrus Berry" and p_side == "mine" and tr_p.hp and tr_p.hp.get("kind") == "exact":
                            cur_hp = int(tr_p.hp["current"])
                            max_hp = int(tr_p.hp["max"])
                            if 0 < cur_hp <= max_hp // 2:
                                heal_amt = max(1, max_hp // 4)
                                after_hp = {"kind": "exact", "current": min(max_hp, cur_hp + heal_amt), "max": max_hp}
                                emit_damage_for_slot(psl, after_hp, source_kind="item", source_name="Sitrus Berry", phase="action")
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
                    can_attr_move = (
                        current_move_actor_slot is not None
                        and current_move_name is not None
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
                    elif sign < 0 and can_attr_move:
                        emit_damage_for_slot(sr.slot, hp_d, source_kind="move", phase="action")
                    elif sign > 0 and nearby_heal:
                        if self.active_terrain == "Grassy":
                            emit_damage_for_slot(sr.slot, hp_d, source_kind="field", source_name="Grassy Terrain", phase="end_of_turn")
                        else:
                            emit_damage_for_slot(sr.slot, hp_d, source_kind="item", source_name="Leftovers", phase="end_of_turn")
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
                            raw_a, roster=self.foe_roster or None, nicknames=self.foe_nicknames or None, min_fuzzy=0.62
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
                            pp_la = parse_popup_zh(
                                r_la.text,
                                side_hint="foe",
                                dex=self.dex,
                                mine_roster=self.mine_roster,
                                foe_roster=self.foe_roster,
                                nicknames=self.nicknames,
                                foe_nicknames=self.foe_nicknames,
                            )
                            if pp_la and pp_la.kind == "ability_popup" and pp_la.ability:
                                la_abs.add(pp_la.ability)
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
                    elif recalled_sl and end_hud is not None:
                        esr = end_hud.slots.get(recalled_sl)
                        if esr and esr.present:
                            esp = self._resolve_hud_species(esr)
                            if esp and esp not in excl_sp:
                                actors_to_send.append(esp)
                for sp in actors_to_send:
                    if parsed.side == "foe":
                        self._ensure_foe_in_roster(sp)
                    existing_slot = self._slot_of(parsed.side, sp)
                    if existing_slot is not None and not self.slots[existing_slot].fainted:
                        continue
                    reason = "lead" if turn_num == 0 else "voluntary"
                    target_slot: str | None = None
                    if pending_recall_slot[parsed.side]:
                        target_slot = pending_recall_slot[parsed.side]
                        pending_recall_slot[parsed.side] = None
                        reason = "voluntary"
                    elif pending_faint_slots[parsed.side]:
                        target_slot = pending_faint_slots[parsed.side].pop(0)
                        reason = "faint_replacement"
                    else:
                        target_slot = end_slot_by_species.get((parsed.side, sp)) or self._pick_free_slot(parsed.side)
                    self._update_slot_occupancy(target_slot, sp)
                    last_sent_slot[parsed.side] = target_slot
                    events.append({
                        "type": "switch",
                        "side": parsed.side,
                        "slot": target_slot,
                        "species": sp,
                        "reason": reason,
                        **({"hp": dict(self.slots[target_slot].hp)} if self.slots[target_slot].hp else {}),
                    })
                continue

            if parsed.kind in ("recall", "pivot_withdraw") and parsed.side:
                sl = _resolve_slot_flex(parsed.side, parsed.actor, str(parsed.extra.get("rawActor") or ""))
                if sl:
                    pending_recall_slot[parsed.side] = sl
                continue

            if parsed.kind == "drag_in" and parsed.side and parsed.actor:
                sp_dr = parsed.actor
                if parsed.side == "foe":
                    self._ensure_foe_in_roster(sp_dr)
                existing_slot = self._slot_of(parsed.side, sp_dr)
                if existing_slot is None or self.slots[existing_slot].fainted:
                    target_slot = (
                        end_slot_by_species.get((parsed.side, sp_dr))
                        or (self.mine_slots[0] if parsed.side == "mine" else self.foe_slots[0])
                    )
                    self._update_slot_occupancy(target_slot, sp_dr)
                    last_sent_slot[parsed.side] = target_slot
                    events.append({
                        "type": "switch",
                        "side": parsed.side,
                        "slot": target_slot,
                        "species": sp_dr,
                        "reason": "drag_in",
                        **({"hp": dict(self.slots[target_slot].hp)} if self.slots[target_slot].hp else {}),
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
                continue

            if parsed.kind == "weather_suppress":
                # Cloud Nine / Air Lock entry banner ("天气的影响消失了！")
                for side_k in ("foe", "mine"):
                    cand_s = last_sent_slot.get(side_k)
                    check_slots = [cand_s] if cand_s else (self.foe_slots if side_k == "foe" else self.mine_slots)
                    for s_w in check_slots:
                        if not s_w:
                            continue
                        sp_w = self.slots[s_w].battle_form or self.slots[s_w].species
                        pf_w = self.dex.pokemon.get(sp_w) if sp_w else None
                        if pf_w:
                            for ab_w in ("Cloud Nine", "Air Lock"):
                                if ab_w in pf_w.abilities and (s_w, ab_w) not in emitted_abilities_turn:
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
                # If weather starts right after a switch-in (entry ability like Drought/Snow Warning), emit ability_trigger first!
                if parsed.action == "set":
                    ab = _WEATHER_ABILITIES.get(parsed.weather)
                    setter_slot = None
                    setter_side: Literal["mine", "foe"] | None = None
                    if ab:
                        for side_k in ("mine", "foe"):
                            cand_s = last_sent_slot.get(side_k)
                            check_slots = [cand_s] if cand_s else (self.mine_slots if side_k == "mine" else self.foe_slots)
                            for s in check_slots:
                                if not s:
                                    continue
                                sp = self.slots[s].battle_form or self.slots[s].species
                                pf = self.dex.pokemon.get(sp) if sp else None
                                if pf and ab in pf.abilities:
                                    setter_slot = s
                                    setter_side = side_k  # type: ignore[assignment]
                                    break
                            if setter_slot:
                                break
                    if setter_slot and setter_side and ab:
                        if (setter_slot, ab) not in emitted_abilities_turn:
                            emitted_abilities_turn.add((setter_slot, ab))
                            events.append({
                                "type": "ability_trigger",
                                "side": setter_side,
                                "slot": setter_slot,
                                "ability": ab,
                                "phase": "entry" if (turn_num == 0 or last_sent_slot.get(setter_side) == setter_slot) else "reactive",
                            })
                    else:
                        events.append({"type": "weather", "weather": parsed.weather, "action": "set"})
                else:
                    events.append({"type": "weather", "weather": parsed.weather, "action": "end"})
                continue

            if parsed.kind == "terrain" and parsed.terrain:
                if parsed.action == "set":
                    self.active_terrain = parsed.terrain
                    # Avoid duplicating terrain set when Surge ability_trigger already handles it
                    events.append({"type": "terrain", "terrain": parsed.terrain, "action": "set"})
                else:
                    if self.active_terrain == parsed.terrain:
                        self.active_terrain = None
                    events.append({"type": "terrain", "terrain": parsed.terrain, "action": "end"})
                continue

            if parsed.kind == "side_condition" and parsed.side and parsed.side_condition:
                events.append({
                    "type": "side_condition",
                    "side": parsed.side,
                    "condition": parsed.side_condition,
                    "action": parsed.action or "start",
                })
                continue

            if parsed.kind == "field_condition" and parsed.field_condition:
                events.append({
                    "type": "field_condition",
                    "condition": parsed.field_condition,
                    "action": parsed.action or "start",
                })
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
                events.append(move_ev)
                if parsed.side == "foe":
                    moved_foe_slots_turn.add(sl)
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
                    sk_rd = "weather" if src_rd == "Sand" else "status"
                    for ev_rd in reversed(events[-4:]):
                        if ev_rd.get("type") == "damage" and ev_rd.get("targetSlot") == tsl_rd and ev_rd.get("sourceKind") == "unknown":
                            ev_rd["sourceKind"] = sk_rd
                            ev_rd["sourceName"] = src_rd
                            ev_rd["phase"] = "end_of_turn"
                            break
                continue

            if parsed.kind in ("helping_hand", "drain_heal"):
                continue

            if parsed.kind == "disguise_bust" and parsed.target_side:
                tsl_d = _resolve_slot_flex(parsed.target_side, parsed.target, str(parsed.extra.get("rawTarget") or ""))
                if tsl_d:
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
                    for ev_c in reversed(events[-4:]):
                        if ev_c.get("type") == "damage" and ev_c.get("targetSlot") == tsl_c and ev_c.get("sourceKind") == "unknown":
                            ev_c["sourceKind"] = "contact"
                            break
                continue

            if parsed.kind in ("volatile", "move_sealed", "type_change", "stat_drop_blocked", "charge_move", "multihit_count"):
                # Informative battle state captions (Encore, Disable/Cursed Body seal, Libero/Protean type change,
                # Intimidate/Clear Body stat-drop immunity); emit Libero/Protean ability reveal if not yet logged.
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

            if parsed.kind == "recoil_damage" and parsed.side:
                sl = _resolve_slot_flex(parsed.side, parsed.actor, str(parsed.extra.get("rawActor") or ""))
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
                    if parsed.item:
                        src_kind, src_name = "item", parsed.item
                        if (sl, parsed.item) not in emitted_items_turn:
                            emitted_items_turn.add((sl, parsed.item))
                            events.append({
                                "type": "item_trigger",
                                "side": parsed.side,
                                "slot": sl,
                                "item": parsed.item,
                                "action": "reveal",
                            })
                    elif self.active_terrain == "Grassy":
                        src_kind, src_name = "field", "Grassy Terrain"
                    else:
                        src_kind, src_name = "item", "Leftovers"
                    pending_residual_heal_slots[sl] = f"{src_kind}:{src_name}"
                    for ev in reversed(events[-4:]):
                        if ev.get("type") == "heal" and ev.get("targetSlot") == sl and ev.get("sourceKind") == "unknown":
                            ev["sourceKind"] = src_kind
                            ev["sourceName"] = src_name
                            ev["phase"] = "end_of_turn"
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
                    if current_move_name:
                        ev_st["sourceKind"] = "move"
                        ev_st["sourceName"] = current_move_name
                    events.append(ev_st)
                    self._record_status(tsl, "Healthy" if act_st == "cure" else parsed.status)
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
                        can_attr_lethal = (
                            current_move_name is not None
                            and current_move_actor_slot != sl
                            and (
                                current_move_actor_side != parsed.side
                                or current_move_name in _ALLY_HIT_SPREAD_MOVES
                            )
                        )
                        emit_damage_for_slot(
                            sl,
                            zero_hp,
                            source_kind="move" if can_attr_lethal else "unknown",
                        )
                    events.append({"type": "faint", "side": parsed.side, "slot": sl})
                    self._record_status(sl, "Healthy")
                    tr.fainted = True
                    tr.species = None
                    tr.battle_form = None
                    pending_faint_slots[parsed.side].append(sl)
                continue

        # End-of-turn HUD reconciliation:
        if end_hud is not None and turn_num >= 1:
            self._reconcile_turn_end_hud(
                events,
                end_hud,
                current_move_ev,
                pending_hazard_slots=pending_hazard_slots,
                pending_recoil_slots=pending_recoil_slots,
                pending_residual_heal_slots=pending_residual_heal_slots,
            )

        return events

    def _reconcile_turn_end_hud(
        self,
        events: list[dict[str, Any]],
        end_hud: HudSnapshot,
        last_move_ev: dict[str, Any] | None,
        *,
        pending_hazard_slots: dict[str, str] | None = None,
        pending_recoil_slots: dict[str, str] | None = None,
        pending_residual_heal_slots: dict[str, str] | None = None,
    ) -> None:
        # Count distinct opposing damaging moves this turn per target side for safe attribution
        moves_by_side: dict[str, list[dict[str, Any]]] = {"mine": [], "foe": []}
        for ev in events:
            if ev.get("type") == "move" and not ev.get("failed") and not ev.get("missed") and not ev.get("protected") and not ev.get("immune"):
                mv = self.dex.moves.get(ev["move"])
                if mv and mv.category in ("Physical", "Special"):
                    side = "mine" if ev["actorSlot"].startswith("mine_") else "foe"
                    moves_by_side[side].append(ev)

        top = parse_top_field_banner(end_hud.top_banner)
        if top and top["kind"] == "terrain":
            self.active_terrain = top["value"]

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

            # 1. Explicit pending hazard / recoil / residual heal captions win over generic move attribution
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
            if sign > 0 and (
                (pending_residual_heal_slots and slot in pending_residual_heal_slots)
                or self.active_terrain == "Grassy"
            ):
                spec = (pending_residual_heal_slots or {}).get(slot)
                if spec and ":" in spec:
                    sk, sn = spec.split(":", 1)
                else:
                    sk, sn = "field", "Grassy Terrain"
                events.append({
                    "type": "heal",
                    "targetSlot": slot,
                    "hpBefore": dict(tr.hp),
                    "hpAfter": dict(hp_after),
                    "sourceKind": sk,
                    "sourceName": sn,
                    "phase": "end_of_turn",
                })
                self._record_hp(slot, hp_after)
                continue

            opp_side = "foe" if tr.side == "mine" else "mine"
            cand_moves = moves_by_side[opp_side]
            # Only attribute to a single opposing move if the slot occupant did NOT switch AFTER that move!
            safe_mv: dict[str, Any] | None = None
            if sign < 0 and len(cand_moves) == 1:
                mv_ev = cand_moves[0]
                mv_idx = events.index(mv_ev)
                switched_after = any(
                    ek.get("type") == "switch" and ek.get("slot") == slot
                    for ek in events[mv_idx + 1:]
                )
                if not switched_after:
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
                ev_kind = "damage" if sign < 0 else "heal"
                events.append({
                    "type": ev_kind,
                    "targetSlot": slot,
                    "hpBefore": dict(tr.hp),
                    "hpAfter": dict(hp_after),
                    "sourceKind": "unknown",
                    "phase": "action",
                })
                self._record_hp(slot, hp_after)

        # Deterministic HUD status-badge reconciliation (recovers missed inflict/cure captions such as Glare/Lum)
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
            else:
                # Official HUD renders one purple badge for both Poisoned and Badly Poisoned
                effective_st = "Badly Poisoned" if (hud_st == "Poisoned" and tr.status == "Badly Poisoned") else hud_st
                if tr.status != effective_st:
                    ev_st: dict[str, Any] = {
                        "type": "status",
                        "targetSlot": slot,
                        "status": effective_st,
                        "action": "inflict",
                    }
                    opp_moves = [
                        ev for ev in events
                        if ev.get("type") == "move"
                        and not ev.get("failed") and not ev.get("missed")
                        and not ev.get("protected") and not ev.get("immune")
                        and ("foe" if ev["actorSlot"].startswith("foe_") else "mine") != tr.side
                    ]
                    if len(opp_moves) == 1:
                        smv = opp_moves[0]
                        ev_st["sourceKind"] = "move"
                        ev_st["sourceName"] = smv["move"]
                        if slot not in smv.setdefault("targetSlots", []):
                            smv["targetSlots"].append(slot)
                    events.append(ev_st)
                    self._record_status(slot, effective_st)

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
        top = parse_top_field_banner(end_hud.top_banner)
        if top:
            if top["kind"] == "weather":
                out["weather"] = top["value"]
            elif top["kind"] == "terrain":
                out["terrain"] = top["value"]
            elif top["kind"] == "field_condition" and top["value"] == "trick_room":
                out["trickRoom"] = True
        return out if slots_out else None
