"""Read-only SQLite Dex adapter over shipped ``champions_dex.sqlite``.

Strictly read-only (``mode=ro`` + ``pragma query_only = on``), compatible with read-only media
and WAL databases, and exposes canonical species, forms, moves, items, natures, Mega stone
mappings, learnsets, and lookup-only aliases without mutating files or depending on CLI scripts.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import LEGACY_STATS
from .calc_host import default_skills_root

_NORM_STRIP_RE = re.compile(r"[\s\-_'’().:：/\\\[\]{}]+")


def normalize_lookup(text: str) -> str:
    """Canonical lookup key matching ``champdex.normalize`` (NFKC + strip separators)."""
    folded = unicodedata.normalize("NFKC", str(text or ""))
    return _NORM_STRIP_RE.sub("", folded.strip().lower())


@dataclass(frozen=True)
class DexPokemon:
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
class DexMove:
    canonical: str
    display_zh: str
    display_ja: str
    type: str
    category: str
    power: int | None
    accuracy: int | None
    pp: int | None
    priority: int
    raw: dict[str, Any]


@dataclass(frozen=True)
class DexItem:
    canonical: str
    display_zh: str
    display_ja: str
    category: str
    required_by: str | None


def default_dex_db_path(skills_root: Path | None = None) -> Path:
    root = (skills_root or default_skills_root()).resolve()
    return root / "pokemon-champions-dex" / "data" / "champions_dex.sqlite"


def _open_readonly_sqlite(db_path: Path) -> sqlite3.Connection:
    resolved = db_path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"missing read-only dex database: {resolved}")
    # Prefer immutable=1 for read-only media / zero WAL sidecar churn; fall back to plain mode=ro.
    try:
        conn = sqlite3.connect(
            f"{resolved.as_uri()}?mode=ro&immutable=1",
            uri=True,
            check_same_thread=False,
        )
    except sqlite3.Error:
        conn = sqlite3.connect(
            f"{resolved.as_uri()}?mode=ro",
            uri=True,
            check_same_thread=False,
        )
    conn.row_factory = sqlite3.Row
    conn.execute("pragma query_only = on")
    return conn


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class ReadOnlyDex:
    """Thread-safe read-only SQLite dex index for skills and adapters."""

    def __init__(self, db_path: Path | None = None, *, skills_root: Path | None = None) -> None:
        self._db_path = (db_path or default_dex_db_path(skills_root)).resolve()
        self._lock = threading.RLock()
        self._conn = _open_readonly_sqlite(self._db_path)
        self.pokemon_map: dict[str, DexPokemon] = {}
        self.move_map: dict[str, DexMove] = {}
        self.item_map: dict[str, DexItem] = {}
        self.learnsets: dict[str, frozenset[str]] = {}
        self.mega_by_stone: dict[str, DexPokemon] = {}
        self.mega_by_base: dict[str, list[DexPokemon]] = {}
        self._alias_index: dict[tuple[str, str], str] = {}
        self._load()

    def _index_alias(self, kind: str, raw: Any, canonical: str) -> None:
        if not raw:
            return
        text = str(raw).strip()
        if not text:
            return
        low = text.lower()
        norm = normalize_lookup(text)
        self._alias_index.setdefault((kind, low), canonical)
        if norm:
            self._alias_index.setdefault((kind, norm), canonical)

    def _load(self) -> None:
        c = self._conn
        for row in c.execute("SELECT * FROM pokemon"):
            canon = str(row["canonical"])
            raw_stats = json.loads(row["stats_json"] or "{}")
            stats = {LEGACY_STATS.get(k, k): int(v) for k, v in raw_stats.items()}
            fact = DexPokemon(
                canonical=canon,
                display_zh=str(row["display_name"] or canon),
                display_ja=str(row["display_name_ja"] or canon),
                national_dex_no=_int_or_none(row["national_dex_no"]),
                types=tuple(json.loads(row["types_json"] or "[]")),
                stats=stats,
                abilities=tuple(json.loads(row["abilities_json"] or "[]")),
                weight=float(row["weight"]) if row["weight"] is not None else None,
                is_mega=bool(row["is_mega"]),
                base_species=str(row["base_species"] or canon),
                required_item=str(row["required_item"]) if row["required_item"] else None,
            )
            self.pokemon_map[canon] = fact
            self._index_alias("pokemon", canon, canon)
            self._index_alias("pokemon", fact.display_zh, canon)
            self._index_alias("pokemon", fact.display_ja, canon)
            if fact.is_mega:
                self.mega_by_base.setdefault(fact.base_species, []).append(fact)
                if fact.required_item:
                    self.mega_by_stone[fact.required_item] = fact

        for row in c.execute("SELECT * FROM moves"):
            canon = str(row["canonical"])
            if canon == "(No Move)":
                continue
            raw = json.loads(row["raw_json"] or "{}")
            mv = DexMove(
                canonical=canon,
                display_zh=str(row["display_name"] or canon),
                display_ja=str(row["display_name_ja"] or canon),
                type=str(row["type"] or "Typeless"),
                category=str(row["category"] or "Status"),
                power=_int_or_none(row["power"]),
                accuracy=_int_or_none(row["accuracy"]),
                pp=_int_or_none(row["pp"]),
                priority=int(row["priority"]) if row["priority"] is not None else 0,
                raw=raw,
            )
            self.move_map[canon] = mv
            self._index_alias("move", canon, canon)
            self._index_alias("move", mv.display_zh, canon)
            self._index_alias("move", mv.display_ja, canon)

        for row in c.execute("SELECT * FROM items"):
            canon = str(row["canonical"])
            req_by = self.mega_by_stone[canon].canonical if canon in self.mega_by_stone else None
            it = DexItem(
                canonical=canon,
                display_zh=str(row["display_name"] or canon),
                display_ja=str(row["display_name_ja"] or canon),
                category=str(row["category"] or ""),
                required_by=req_by,
            )
            self.item_map[canon] = it
            self._index_alias("item", canon, canon)
            self._index_alias("item", it.display_zh, canon)
            self._index_alias("item", it.display_ja, canon)

        by_sp: dict[str, set[str]] = {}
        for row in c.execute("SELECT pokemon, move FROM learnsets"):
            mv_c = str(row["move"])
            if mv_c == "(No Move)":
                continue
            by_sp.setdefault(str(row["pokemon"]), set()).add(mv_c)
        self.learnsets = {k: frozenset(v) for k, v in by_sp.items()}

        # Aliases are strictly lookup-only, never returned as display_name.
        for row in c.execute("SELECT kind, normalized, alias, canonical FROM aliases"):
            etype = str(row["kind"] or "").strip().lower()
            canon = str(row["canonical"] or "")
            if not etype or not canon:
                continue
            self._index_alias(etype, row["normalized"], canon)
            self._index_alias(etype, row["alias"], canon)

        # Optional lookup-only additions shipped next to `champions_dex.sqlite` (matches champdex).
        qa_path = self._db_path.parent / "query_aliases.json"
        if qa_path.is_file():
            try:
                raw_qa = json.loads(qa_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw_qa = {}
            if isinstance(raw_qa, dict):
                groups: dict[tuple[str, str], set[str]] = {}
                for qkind, rows in raw_qa.items():
                    if not isinstance(rows, dict):
                        continue
                    ekind = str(qkind).strip().lower()
                    for canon, aliases in rows.items():
                        if not isinstance(aliases, list):
                            continue
                        for alias in aliases:
                            norm = normalize_lookup(alias)
                            if norm:
                                groups.setdefault((ekind, norm), set()).add(str(canon))
                valid_maps = {"pokemon": self.pokemon_map, "move": self.move_map, "item": self.item_map}
                for (ekind, norm), targets in groups.items():
                    if len(targets) != 1:
                        continue
                    target = next(iter(targets))
                    valid = valid_maps.get(ekind)
                    if valid is not None and target not in valid:
                        continue
                    self._alias_index.setdefault((ekind, norm), target)

    def resolve_canonical(self, kind: str, query: str) -> str | None:
        ekind = str(kind).strip().lower()
        raw = str(query or "").strip().lower()
        hit = self._alias_index.get((ekind, raw))
        if hit is not None:
            return hit
        norm = normalize_lookup(query)
        return self._alias_index.get((ekind, norm)) if norm else None

    def pokemon(self, name: str) -> DexPokemon | None:
        return self.pokemon_map.get(name)

    def move(self, name: str) -> DexMove | None:
        return self.move_map.get(name)

    def item(self, name: str) -> DexItem | None:
        return self.item_map.get(name)

    def can_learn(self, species: str, move: str) -> bool:
        return move in self.learnsets.get(species, frozenset())

    def close(self) -> None:
        with self._lock:
            self._conn.close()


__all__ = (
    "DexItem",
    "DexMove",
    "DexPokemon",
    "ReadOnlyDex",
    "default_dex_db_path",
    "normalize_lookup",
)
