"""Read-only loader for Showdown-reflected Champions mechanics (`dex_mechanics.json`).

Pure Python stdlib only (no `quickjs`/`fastapi` dependencies) so both `pcui.replay` and
`pcui.replay_video` share the exact same single source of truth generated alongside
`showdown_sim.bundle.js` by `dev/update/calc/build_showdown_bundle.mjs`.
"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MECHANICS_PATH = Path(__file__).resolve().parent / "dex_mechanics.json"


@dataclass(frozen=True)
class DexMechanics:
    raw: dict[str, Any]
    moves: dict[str, dict[str, Any]]
    condition_durations: dict[str, dict[str, dict[str, Any]]]
    entry_abilities: dict[str, dict[str, Any]]
    entry_items: frozenset[str]
    weather_abilities: dict[str, str]
    terrain_abilities: dict[str, str]
    weather_suppress_abilities: frozenset[str]
    mold_breaker_abilities: frozenset[str]
    contact_damage_abilities: frozenset[str]
    contact_damage_items: frozenset[str]
    contact_status_abilities: dict[str, frozenset[str]]
    attacker_status_abilities: dict[str, frozenset[str]]
    end_of_turn_status_items: dict[str, str]
    stat_drop_block_abilities: frozenset[str]
    stat_drop_block_items: frozenset[str]
    powder_block_abilities: frozenset[str]
    powder_block_items: frozenset[str]
    priority_block_abilities: frozenset[str]
    ground_immune_abilities: frozenset[str]
    ground_immune_items: frozenset[str]
    sand_immune_abilities: frozenset[str]
    sand_immune_items: frozenset[str]
    choice_items: frozenset[str]
    assault_vest_legal: bool
    priority_modify_abilities: frozenset[str]
    healing_moves: frozenset[str]
    heal_abilities: frozenset[str]
    consumable_items: frozenset[str]

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DexMechanics":
        rules = data.get("rules") or {}
        return cls(
            raw=data,
            moves=dict(data.get("moves") or {}),
            condition_durations=dict(data.get("conditionDurations") or {}),
            entry_abilities=dict(rules.get("entryAbilities") or {}),
            entry_items=frozenset(rules.get("entryItems") or ()),
            weather_abilities=dict(rules.get("weatherAbilities") or {}),
            terrain_abilities=dict(rules.get("terrainAbilities") or {}),
            weather_suppress_abilities=frozenset(rules.get("weatherSuppressAbilities") or ()),
            mold_breaker_abilities=frozenset(rules.get("moldBreakerAbilities") or ()),
            contact_damage_abilities=frozenset(rules.get("contactDamageAbilities") or ()),
            contact_damage_items=frozenset(rules.get("contactDamageItems") or ()),
            contact_status_abilities={
                k: frozenset(v) for k, v in (rules.get("contactStatusAbilities") or {}).items()
            },
            attacker_status_abilities={
                k: frozenset(v) for k, v in (rules.get("attackerStatusAbilities") or {}).items()
            },
            end_of_turn_status_items=dict(rules.get("endOfTurnStatusItems") or {}),
            stat_drop_block_abilities=frozenset(rules.get("statDropBlockAbilities") or ()),
            stat_drop_block_items=frozenset(rules.get("statDropBlockItems") or ()),
            powder_block_abilities=frozenset(rules.get("powderBlockAbilities") or ()),
            powder_block_items=frozenset(rules.get("powderBlockItems") or ()),
            priority_block_abilities=frozenset(rules.get("priorityBlockAbilities") or ()),
            ground_immune_abilities=frozenset(rules.get("groundImmuneAbilities") or ()),
            ground_immune_items=frozenset(rules.get("groundImmuneItems") or ()),
            sand_immune_abilities=frozenset(rules.get("sandImmuneAbilities") or ()),
            sand_immune_items=frozenset(rules.get("sandImmuneItems") or ()),
            choice_items=frozenset(rules.get("choiceItems") or ()),
            assault_vest_legal=bool(rules.get("assaultVestLegal", False)),
            priority_modify_abilities=frozenset(rules.get("priorityModifyAbilities") or ()),
            healing_moves=frozenset(rules.get("healingMoves") or ()),
            heal_abilities=frozenset(rules.get("healAbilities") or ()),
            consumable_items=frozenset(rules.get("consumableItems") or ()),
        )

    def move_info(self, move_name: str | None) -> dict[str, Any]:
        if not move_name:
            return {}
        return self.moves.get(move_name) or {}

    def move_can_inflict_status(self, move_name: str | None, status: str) -> bool:
        if not move_name or not status or status == "Healthy":
            return False
        info = self.move_info(move_name)
        if not info:
            return False
        if status in (info.get("statuses") or ()):
            return True
        # Fling & Psycho Shift can dynamically transfer/inflict statuses depending on item/user state
        if move_name in ("Fling", "Psycho Shift", "Secret Power"):
            return True
        return False

    def move_has_flag(self, move_name: str | None, flag: str) -> bool:
        if not move_name:
            return False
        return flag in (self.move_info(move_name).get("flags") or ())

    def is_recovery_move(self, move_name: str | None) -> bool:
        if not move_name:
            return False
        return bool(self.move_info(move_name).get("isRecoveryMove"))

    def is_drain_move(self, move_name: str | None) -> bool:
        if not move_name:
            return False
        return bool(self.move_info(move_name).get("drain"))

    def is_multihit_move(self, move_name: str | None) -> bool:
        if not move_name:
            return False
        return self.move_info(move_name).get("multihit") is not None

    def condition_duration(self, kind: str, value: str) -> tuple[int, int]:
        """Return `(default_turns, hard_max_turns)` for a timed condition."""
        grp = self.condition_durations.get(kind) or {}
        spec = grp.get(value)
        if not spec:
            return (5, 8) if kind in ("weather", "terrain") else (5, 5)
        return (int(spec.get("default", 5)), int(spec.get("max", spec.get("default", 5))))


_LOCK = threading.Lock()
_CACHED: DexMechanics | None = None


def get_dex_mechanics(path: Path | None = None) -> DexMechanics:
    global _CACHED
    if path is not None:
        return DexMechanics.from_dict(json.loads(path.read_text(encoding="utf-8")))
    with _LOCK:
        if _CACHED is None:
            if not MECHANICS_PATH.is_file():
                raise FileNotFoundError(f"missing dex_mechanics.json: {MECHANICS_PATH}")
            _CACHED = DexMechanics.from_dict(json.loads(MECHANICS_PATH.read_text(encoding="utf-8")))
        return _CACHED
