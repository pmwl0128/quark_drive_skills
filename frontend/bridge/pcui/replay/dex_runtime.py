"""In-process read-only Dex runtime for the Replay Inference Engine.

Loads canonical Pokémon, moves, items, abilities, natures, Mega stone mappings and learnsets once
from the shipped read-only `champions_dex.sqlite` (`immutable=1`), while delegating trilingual /
fuzzy / Mega-compose resolution to `champdex.resolve_name` so the dex remains the single naming
authority across the entire project.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..paths import SKILLS_ROOT

_DEX_SCRIPTS = SKILLS_ROOT / "pokemon-champions-dex/scripts"
_DEX_DB = SKILLS_ROOT / "pokemon-champions-dex/data/champions_dex.sqlite"
_SHORT_TO_SMOGON = {"hp": "hp", "at": "atk", "df": "def", "sa": "spa", "sd": "spd", "sp": "spe"}


def _import_champdex():
    if str(_DEX_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(_DEX_SCRIPTS))
    import champdex  # type: ignore[import-not-found]
    return champdex


@dataclass(frozen=True)
class PokemonFact:
    canonical: str
    display_zh: str
    display_ja: str
    national_dex_no: int | None
    types: tuple[str, ...]
    stats: dict[str, int]
    abilities: tuple[str, ...]
    weight: float | None
    is_mega: bool
    base_species: str
    required_item: str | None


@dataclass(frozen=True)
class MoveFact:
    canonical: str
    display_zh: str
    display_ja: str
    type: str
    category: str
    power: int | None
    accuracy: int | None
    pp: int | None
    priority: int
    is_spread: bool
    is_ohko: bool
    is_multihit: bool
    is_powder: bool
    is_sound: bool
    makes_contact: bool
    raw: dict[str, Any]


@dataclass(frozen=True)
class ItemFact:
    canonical: str
    display_zh: str
    display_ja: str
    category: str
    required_by: str | None


@dataclass(frozen=True)
class NatureFact:
    canonical: str
    display_zh: str
    display_ja: str
    up_stat: str | None
    down_stat: str | None

    def mult(self, stat: str) -> float:
        if self.up_stat == stat:
            return 1.1
        if self.down_stat == stat:
            return 0.9
        return 1.0


class DexRuntime:
    """Thread-safe in-process read-only dex index."""

    def __init__(self, db_path: Path | None = None) -> None:
        self._db_path = (db_path or _DEX_DB).resolve()
        self._champdex = _import_champdex()
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            f"{self._db_path.as_uri()}?mode=ro&immutable=1",
            uri=True,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("pragma query_only = on")

        self.pokemon_map: dict[str, PokemonFact] = {}
        self.move_map: dict[str, MoveFact] = {}
        self.item_map: dict[str, ItemFact] = {}
        self.ability_map: dict[str, tuple[str, str]] = {}
        self.nature_map: dict[str, NatureFact] = {}
        self.learnsets: dict[str, frozenset[str]] = {}
        self.mega_by_base: dict[str, list[PokemonFact]] = {}
        self.mega_by_stone: dict[str, PokemonFact] = {}
        self._resolve_cache: dict[tuple[str, str, bool], dict[str, Any]] = {}
        self._load_all()

    def _load_all(self) -> None:
        c = self._conn
        stone_to_mega: dict[str, str] = {}
        for row in c.execute("SELECT * FROM pokemon"):
            canon = str(row["canonical"])
            raw_stats = json.loads(row["stats_json"] or "{}")
            stats = {sm: int(raw_stats[sh]) for sh, sm in _SHORT_TO_SMOGON.items() if sh in raw_stats}
            types = tuple(json.loads(row["types_json"] or "[]"))
            abilities = tuple(json.loads(row["abilities_json"] or "[]"))
            is_mega = bool(row["is_mega"])
            base = str(row["base_species"] or canon)
            req_item = str(row["required_item"]) if row["required_item"] else None
            fact = PokemonFact(
                canonical=canon,
                display_zh=str(row["display_name"] or canon),
                display_ja=str(row["display_name_ja"] or canon),
                national_dex_no=int(row["national_dex_no"]) if row["national_dex_no"] is not None else None,
                types=types,
                stats=stats,
                abilities=abilities,
                weight=float(row["weight"]) if row["weight"] is not None else None,
                is_mega=is_mega,
                base_species=base,
                required_item=req_item,
            )
            self.pokemon_map[canon] = fact
            if is_mega:
                self.mega_by_base.setdefault(base, []).append(fact)
                if req_item:
                    self.mega_by_stone[req_item] = fact
                    stone_to_mega[req_item] = canon

        for row in c.execute("SELECT * FROM moves"):
            canon = str(row["canonical"])
            if canon == "(No Move)":
                continue
            raw = json.loads(row["raw_json"] or "{}")
            power = self._int_or_none(row["power"])
            acc = self._int_or_none(row["accuracy"])
            pp = self._int_or_none(row["pp"])
            prio = int(row["priority"]) if row["priority"] is not None else 0
            is_spread = bool(raw.get("isSpread"))
            is_ohko = bool(raw.get("isOHKO") or raw.get("ohko"))
            is_multihit = bool(raw.get("isMultiHit") or raw.get("multihit") or raw.get("hits"))
            is_powder = bool(raw.get("isPowder") or canon in {
                "Spore", "Sleep Powder", "Stun Spore", "Poison Powder", "Rage Powder",
                "Cotton Spore", "Magic Powder", "Powder",
            })
            is_sound = bool(raw.get("isSound"))
            makes_contact = bool(raw.get("makesContact"))
            self.move_map[canon] = MoveFact(
                canonical=canon,
                display_zh=str(row["display_name"] or canon),
                display_ja=str(row["display_name_ja"] or canon),
                type=str(row["type"] or "Typeless"),
                category=str(row["category"] or "Status"),
                power=power,
                accuracy=acc,
                pp=pp,
                priority=prio,
                is_spread=is_spread,
                is_ohko=is_ohko,
                is_multihit=is_multihit,
                is_powder=is_powder,
                is_sound=is_sound,
                makes_contact=makes_contact,
                raw=raw,
            )

        for row in c.execute("SELECT * FROM items"):
            canon = str(row["canonical"])
            self.item_map[canon] = ItemFact(
                canonical=canon,
                display_zh=str(row["display_name"] or canon),
                display_ja=str(row["display_name_ja"] or canon),
                category=str(row["category"] or ""),
                required_by=stone_to_mega.get(canon),
            )

        for row in c.execute("SELECT * FROM abilities"):
            canon = str(row["canonical"])
            self.ability_map[canon] = (
                str(row["display_name"] or canon),
                str(row["display_name_ja"] or canon),
            )

        for row in c.execute("SELECT * FROM natures"):
            canon = str(row["canonical"])
            self.nature_map[canon] = NatureFact(
                canonical=canon,
                display_zh=str(row["display_name"] or canon),
                display_ja=str(row["display_name_ja"] or canon),
                up_stat=str(row["up_stat"]) if row["up_stat"] else None,
                down_stat=str(row["down_stat"]) if row["down_stat"] else None,
            )

        tmp_learn: dict[str, set[str]] = {}
        for row in c.execute("SELECT pokemon, move FROM learnsets"):
            tmp_learn.setdefault(str(row["pokemon"]), set()).add(str(row["move"]))
        self.learnsets = {k: frozenset(v) for k, v in tmp_learn.items()}

    @staticmethod
    def _int_or_none(val: Any) -> int | None:
        if val in (None, ""):
            return None
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    def resolve(self, kind: str, raw: str, *, fuzzy: bool = True) -> dict[str, Any]:
        """Resolve any zh/ja/en name via the authoritative `champdex.resolve_name`."""
        text = str(raw or "").strip()
        if not text:
            return {"ok": False, "query": raw, "canonical": None, "error": {"code": "bad_input", "message": "empty name"}}
        key = (kind, text, fuzzy)
        with self._lock:
            cached = self._resolve_cache.get(key)
            if cached is not None:
                return cached
            res = self._champdex.resolve_name(self._conn, kind, text, fuzzy=fuzzy)
            if len(self._resolve_cache) > 16384:
                self._resolve_cache.clear()
            self._resolve_cache[key] = res
            return res

    def resolve_canonical(self, kind: str, raw: str, *, fuzzy: bool = True) -> str | None:
        res = self.resolve(kind, raw, fuzzy=fuzzy)
        return res.get("canonical") if res.get("ok") else None

    def canonical_name(self, kind: str, raw: str, *, fuzzy: bool = True) -> str:
        return self.resolve_canonical(kind, raw, fuzzy=fuzzy) or raw

    def pokemon(self, canonical: str) -> PokemonFact | None:
        return self.pokemon_map.get(canonical)

    def move(self, canonical: str) -> MoveFact | None:
        return self.move_map.get(canonical)

    def item(self, canonical: str) -> ItemFact | None:
        return self.item_map.get(canonical)

    def nature(self, canonical: str) -> NatureFact | None:
        return self.nature_map.get(canonical)

    def mega_forms_of(self, base_species: str) -> list[PokemonFact]:
        fact = self.pokemon_map.get(base_species)
        base = fact.base_species if fact else base_species
        return list(self.mega_by_base.get(base, ()))

    def effective_battle_form(self, species: str, item: str | None) -> str:
        """Return actual Mega form when base species holds its own Mega Stone."""
        fact = self.pokemon_map.get(species)
        if not fact:
            return species
        if fact.is_mega:
            return fact.canonical
        if item:
            mega = self.mega_by_stone.get(item)
            if mega is not None and mega.base_species == fact.canonical:
                return mega.canonical
        return fact.canonical

    def base_species_of(self, species: str) -> str:
        fact = self.pokemon_map.get(species)
        return fact.base_species if fact else species

    def can_learn(self, species: str, move: str) -> bool:
        if move == "Struggle":
            return True
        if move in self.learnsets.get(species, ()):
            return True
        fact = self.pokemon_map.get(species)
        if fact and fact.is_mega:
            return move in self.learnsets.get(fact.base_species, ())
        return False

    def display_name(self, kind: str, canonical: str, lang: str) -> str:
        if lang == "en":
            return canonical
        if kind == "pokemon":
            p = self.pokemon_map.get(canonical)
            return (p.display_zh if lang == "zh" else p.display_ja) if p else canonical
        if kind == "move":
            m = self.move_map.get(canonical)
            return (m.display_zh if lang == "zh" else m.display_ja) if m else canonical
        if kind == "item":
            it = self.item_map.get(canonical)
            return (it.display_zh if lang == "zh" else it.display_ja) if it else canonical
        if kind == "ability":
            ab = self.ability_map.get(canonical)
            return (ab[0] if lang == "zh" else ab[1]) if ab else canonical
        if kind == "nature":
            nt = self.nature_map.get(canonical)
            return (nt.display_zh if lang == "zh" else nt.display_ja) if nt else canonical
        return canonical

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_DEFAULT_DEX: DexRuntime | None = None
_DEFAULT_LOCK = threading.Lock()


def get_dex_runtime() -> DexRuntime:
    global _DEFAULT_DEX
    with _DEFAULT_LOCK:
        if _DEFAULT_DEX is None:
            _DEFAULT_DEX = DexRuntime()
        return _DEFAULT_DEX
