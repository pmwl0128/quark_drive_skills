"""Self-contained read-only Champions Dex lookup for the video ingestion pipeline.

Depends ONLY on Python stdlib (`sqlite3`, `json`, `re`, `difflib`) and the shipped read-only
`champions_dex.sqlite`, keeping `replay_video` completely free of `quickjs`/`fastapi`/`pcui.replay`
runtime dependencies so it can run inside standalone desktop wrappers or lightweight CV venvs.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any


def default_dex_db() -> Path:
    env = os.environ.get("QD_CHAMPIONS_DEX_DB", "").strip()
    if env:
        return Path(env).expanduser()
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / ".agents" / "skills" / "pokemon-champions-dex" / "data" / "champions_dex.sqlite"
        if cand.is_file():
            return cand
    raise FileNotFoundError("cannot locate champions_dex.sqlite")


def _norm(text: str) -> str:
    s = unicodedata.normalize("NFKC", text or "")
    s = re.sub(r"[\s·・\-_'’\"“”()（）!！?？,，。.:：~～]+", "", s).lower()
    return s


@dataclass(frozen=True)
class DexPokemon:
    canonical: str
    display_zh: str
    display_ja: str
    base_species: str
    is_mega: bool
    required_item: str | None
    types: tuple[str, ...]
    abilities: tuple[str, ...]
    stats: dict[str, int]


@dataclass(frozen=True)
class DexMove:
    canonical: str
    display_zh: str
    type: str
    category: str
    priority: int
    is_spread: bool
    is_multihit: bool
    pp: int | None = None


class VideoDex:
    """Closed-vocabulary name & fact resolver for OCR battle captions and HUD labels."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = (db_path or default_dex_db()).resolve()
        conn = sqlite3.connect(f"{self.db_path.as_uri()}?mode=ro&immutable=1", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            self.pokemon: dict[str, DexPokemon] = {}
            self.moves: dict[str, DexMove] = {}
            self.items: dict[str, str] = {}  # canonical -> display_zh
            self.abilities: dict[str, str] = {}  # canonical -> display_zh
            self.mega_by_base: dict[str, list[DexPokemon]] = {}
            self.mega_by_stone: dict[str, DexPokemon] = {}

            self._poke_exact: dict[str, list[str]] = {}
            self._move_exact: dict[str, str] = {}
            self._item_exact: dict[str, str] = {}
            self._ab_exact: dict[str, str] = {}
            self._zh_to_pokemon: dict[str, list[str]] = {}
            self.learnsets: dict[str, set[str]] = {}
            self.move_learners: dict[str, set[str]] = {}

            for r in conn.execute("SELECT * FROM pokemon"):
                canon = str(r["canonical"])
                zh = str(r["display_name"] or canon)
                ja = str(r["display_name_ja"] or canon)
                base = str(r["base_species"] or canon)
                is_mega = bool(r["is_mega"])
                req_item = str(r["required_item"]) if r["required_item"] else None
                raw_stats = json.loads(r["stats_json"] or "{}")
                stats = {
                    "hp": int(raw_stats.get("hp", 0)),
                    "atk": int(raw_stats.get("at", 0)),
                    "def": int(raw_stats.get("df", 0)),
                    "spa": int(raw_stats.get("sa", 0)),
                    "spd": int(raw_stats.get("sd", 0)),
                    "spe": int(raw_stats.get("sp", 0)),
                }
                p = DexPokemon(
                    canonical=canon,
                    display_zh=zh,
                    display_ja=ja,
                    base_species=base,
                    is_mega=is_mega,
                    required_item=req_item,
                    types=tuple(json.loads(r["types_json"] or "[]")),
                    abilities=tuple(json.loads(r["abilities_json"] or "[]")),
                    stats=stats,
                )
                self.pokemon[canon] = p
                if is_mega:
                    self.mega_by_base.setdefault(base, []).append(p)
                    if req_item:
                        self.mega_by_stone[req_item] = p
                for alias in (canon, zh, ja):
                    nk = _norm(alias)
                    if nk:
                        self._poke_exact.setdefault(nk, []).append(canon)
                # Strip regional/form suffix in parentheses/hyphens for official in-game HUD display
                # (e.g., "九尾-阿罗拉" displays as "九尾" in battle HUD & captions!)
                zh_short = re.split(r"[-（(]", zh, maxsplit=1)[0].strip()
                if zh_short:
                    self._zh_to_pokemon.setdefault(_norm(zh_short), []).append(canon)
                    self._poke_exact.setdefault(_norm(zh_short), []).append(canon)

            for r in conn.execute("SELECT * FROM moves"):
                canon = str(r["canonical"])
                if canon == "(No Move)":
                    continue
                zh = str(r["display_name"] or canon)
                ja = str(r["display_name_ja"] or canon)
                raw = json.loads(r["raw_json"] or "{}")
                raw_pp = r["pp"]
                pp_str = str(raw_pp).strip() if raw_pp is not None else ""
                pp_val = int(pp_str) if pp_str.isdigit() else None
                m = DexMove(
                    canonical=canon,
                    display_zh=zh,
                    type=str(r["type"] or "Typeless"),
                    category=str(r["category"] or "Status"),
                    priority=int(r["priority"]) if r["priority"] is not None else 0,
                    is_spread=bool(raw.get("isSpread")),
                    is_multihit=bool(raw.get("isMultiHit") or raw.get("multihit") or raw.get("hits")),
                    pp=pp_val,
                )
                self.moves[canon] = m
                for alias in (canon, zh, ja):
                    nk = _norm(alias)
                    if nk:
                        self._move_exact[nk] = canon

            for r in conn.execute("SELECT * FROM items"):
                canon = str(r["canonical"])
                zh = str(r["display_name"] or canon)
                ja = str(r["display_name_ja"] or canon)
                self.items[canon] = zh
                for alias in (canon, zh, ja):
                    nk = _norm(alias)
                    if nk:
                        self._item_exact[nk] = canon

            for r in conn.execute("SELECT * FROM abilities"):
                canon = str(r["canonical"])
                zh = str(r["display_name"] or canon)
                ja = str(r["display_name_ja"] or canon)
                self.abilities[canon] = zh
                for alias in (canon, zh, ja):
                    nk = _norm(alias)
                    if nk:
                        self._ab_exact[nk] = canon

            # Also ingest explicit aliases table if present
            try:
                for r in conn.execute("SELECT entity_type, alias_norm, canonical FROM aliases"):
                    et = str(r["entity_type"])
                    an = _norm(str(r["alias_norm"]))
                    cn = str(r["canonical"])
                    if not an:
                        continue
                    if et == "pokemon" and cn in self.pokemon:
                        lst = self._poke_exact.setdefault(an, [])
                        if cn not in lst:
                            lst.append(cn)
                    elif et == "move" and cn in self.moves:
                        self._move_exact.setdefault(an, cn)
                    elif et == "item" and cn in self.items:
                        self._item_exact.setdefault(an, cn)
                    elif et == "ability" and cn in self.abilities:
                        self._ab_exact.setdefault(an, cn)
            except sqlite3.OperationalError:
                pass

            try:
                for r in conn.execute("SELECT pokemon, move FROM learnsets"):
                    pk = str(r["pokemon"])
                    mv = str(r["move"])
                    if pk in self.pokemon and mv in self.moves:
                        self.learnsets.setdefault(pk, set()).add(mv)
                        self.move_learners.setdefault(mv, set()).add(pk)
            except sqlite3.OperationalError:
                pass
        finally:
            conn.close()

    def base_zh_label(self, canonical: str) -> str:
        """Short Chinese in-game HUD label (e.g. `Ninetales-Alola` -> `九尾`, `Mawile` -> `大嘴娃`)."""
        p = self.pokemon.get(canonical)
        if p is None:
            return canonical
        return re.split(r"[-（(]", p.display_zh, maxsplit=1)[0].strip()

    def max_hp_of(self, canonical: str, hp_sp: int) -> int | None:
        p = self.pokemon.get(canonical)
        if p is None:
            return None
        base = p.stats["hp"]
        return 1 if base == 1 else ((2 * base + 31) * 50) // 100 + 60 + int(hp_sp)

    def resolve_pokemon(
        self,
        raw: str,
        *,
        roster: list[str] | None = None,
        nicknames: dict[str, str] | None = None,
        prefer_mega: bool = False,
        min_fuzzy: float = 0.68,
        strict_roster: bool = False,
    ) -> str | None:
        """Resolve a raw OCR species/nickname/mark-prefixed name into a canonical species."""
        q = _norm(raw)
        if not q:
            return None
        # 1. Explicit nickname map (exact then fuzzy)
        if nicknames:
            for nk_raw, sp in nicknames.items():
                if _norm(nk_raw) == q:
                    return sp
            best_nk = max(
                ((SequenceMatcher(None, q, _norm(nk_raw)).ratio(), sp) for nk_raw, sp in nicknames.items()),
                key=lambda x: x[0],
                default=(0.0, None),
            )
            if best_nk[0] >= 0.72 and best_nk[1]:
                return best_nk[1]

        # 2. Restrict/prioritize active match roster (handles regional forms like Ninetales-Alola
        #    and Paldea/Champions marks such as "想睡觉的幽尾玄鱼" -> "Basculegion"!)
        if roster:
            roster_cands: list[tuple[float, str]] = []
            expanded_roster = list(roster)
            if "Rotom" in expanded_roster:
                for rf in ("Rotom-Heat", "Rotom-Wash", "Rotom-Mow", "Rotom-Frost", "Rotom-Fan"):
                    if rf not in expanded_roster:
                        expanded_roster.append(rf)
            for sp in expanded_roster:
                p = self.pokemon.get(sp)
                labels = [sp]
                if p:
                    labels.extend([p.display_zh, self.base_zh_label(sp), p.display_ja])
                    if prefer_mega:
                        for mf in self.mega_by_base.get(p.base_species, ()):
                            labels.extend([mf.canonical, mf.display_zh])
                best_sc = 0.0
                for lb in labels:
                    nl = _norm(lb)
                    if not nl:
                        continue
                    if q == nl:
                        best_sc = 1.0
                        break
                    # Handle title/mark prefix ("想睡觉的幽尾玄鱼" ends with "幽尾玄鱼")
                    if len(nl) >= 2 and q.endswith(nl):
                        best_sc = max(best_sc, 0.96)
                    # Handle single OCR typo on mark-prefixed tail
                    if len(q) > len(nl) and len(nl) >= 2:
                        tail = q[-len(nl):]
                        best_sc = max(best_sc, SequenceMatcher(None, tail, nl).ratio() * 0.94)
                    best_sc = max(best_sc, SequenceMatcher(None, q, nl).ratio())
                if best_sc >= min_fuzzy:
                    roster_cands.append((best_sc, sp))
            if roster_cands:
                roster_cands.sort(key=lambda x: -x[0])
                return roster_cands[0][1]
            if strict_roster:
                if "的" in (raw or ""):
                    tail = raw.rsplit("的", 1)[-1].strip()
                    if tail and tail != raw:
                        return self.resolve_pokemon(
                            tail,
                            roster=roster,
                            nicknames=nicknames,
                            prefer_mega=prefer_mega,
                            min_fuzzy=min_fuzzy,
                            strict_roster=True,
                        )
                return None

        # 3. Closed dex exact lookup
        hits = self._poke_exact.get(q)
        if hits:
            if prefer_mega:
                for c in hits:
                    if self.pokemon[c].is_mega:
                        return c
            for c in hits:
                if not self.pokemon[c].is_mega:
                    return c
            return hits[0]

        # 4. Suffix match for mark-prefixed species ("想睡觉的幽尾玄鱼" -> "幽尾玄鱼")
        if "的" in (raw or ""):
            tail = raw.rsplit("的", 1)[-1].strip()
            if tail and tail != raw:
                sub = self.resolve_pokemon(tail, roster=roster, nicknames=nicknames, prefer_mega=prefer_mega, min_fuzzy=min_fuzzy)
                if sub:
                    return sub

        # 5. Fuzzy fallback over Chinese short labels (only when query length >= 2)
        if len(q) >= 2:
            best_sc = 0.0
            best_can: str | None = None
            for nl, cans in self._zh_to_pokemon.items():
                if abs(len(nl) - len(q)) > 2:
                    continue
                sc = SequenceMatcher(None, q, nl).ratio()
                if sc > best_sc:
                    best_sc = sc
                    best_can = cans[0]
                    if prefer_mega:
                        for c in cans:
                            if self.pokemon[c].is_mega:
                                best_can = c
                                break
            if best_sc >= max(min_fuzzy, 0.74) and best_can:
                return best_can
        return None

    def resolve_move(self, raw: str, *, actor: str | None = None, min_fuzzy: float = 0.66) -> str | None:
        q = _norm(raw)
        if not q:
            return None
        if q in self._move_exact:
            return self._move_exact[q]
        best = max(
            ((SequenceMatcher(None, q, k).ratio(), v) for k, v in self._move_exact.items() if abs(len(k) - len(q)) <= 2),
            key=lambda x: x[0],
            default=(0.0, None),
        )
        if best[0] >= min_fuzzy:
            return best[1]
        # Actor-learnset-constrained fallback: recovers 1-char OCR typos on short 2-char Chinese moves
        # (e.g. `踩脚` -> `跺脚` / Stomping Tantrum for Garchomp) without risking full-dex false hits.
        if actor:
            p = self.pokemon.get(actor)
            lset: set[str] = set(self.learnsets.get(actor, ()))
            if p:
                lset.update(self.learnsets.get(p.base_species, ()))
            if lset:
                scored: list[tuple[float, str]] = []
                q_cjk = {ch for ch in q if "\u4e00" <= ch <= "\u9fff"}
                for mv in lset:
                    mf = self.moves.get(mv)
                    if not mf:
                        continue
                    zh = _norm(mf.display_zh)
                    if abs(len(zh) - len(q)) > 1:
                        continue
                    r = SequenceMatcher(None, q, zh).ratio()
                    if r >= 0.50:
                        if len(q) <= 2 and q_cjk and not (q_cjk & set(zh)):
                            continue
                        scored.append((r, mv))
                if scored:
                    scored.sort(key=lambda x: -x[0])
                    if len(scored) == 1 or (scored[0][0] - scored[1][0]) >= 0.12:
                        return scored[0][1]
        return None

    def resolve_item(self, raw: str, *, min_fuzzy: float = 0.70) -> str | None:
        q = _norm(raw)
        if not q:
            return None
        if q in self._item_exact:
            return self._item_exact[q]
        best = max(
            ((SequenceMatcher(None, q, k).ratio(), v) for k, v in self._item_exact.items() if abs(len(k) - len(q)) <= 2),
            key=lambda x: x[0],
            default=(0.0, None),
        )
        return best[1] if best[0] >= min_fuzzy else None

    def resolve_ability(self, raw: str, *, min_fuzzy: float = 0.66) -> str | None:
        q = _norm(raw)
        if not q:
            return None
        if q in self._ab_exact:
            return self._ab_exact[q]
        best = max(
            ((SequenceMatcher(None, q, k).ratio(), v) for k, v in self._ab_exact.items() if abs(len(k) - len(q)) <= 2),
            key=lambda x: x[0],
            default=(0.0, None),
        )
        return best[1] if best[0] >= min_fuzzy else None

    def can_learn(self, species: str, move: str) -> bool:
        """Return True if `species` (or its base/mega form) can legally learn `move` in Champions."""
        if not species or not move:
            return False
        if move in self.learnsets.get(species, ()):
            return True
        p = self.pokemon.get(species)
        if p:
            if move in self.learnsets.get(p.base_species, ()):
                return True
            for mf in self.mega_by_base.get(p.base_species, ()):
                if move in self.learnsets.get(mf.canonical, ()):
                    return True
        return False

    def infer_species_from_moves(
        self,
        moves: set[str] | list[str],
        *,
        roster: list[str] | None = None,
        exclude: set[str] | None = None,
        strict_roster: bool = False,
    ) -> list[str]:
        """Return non-Mega Champions species capable of learning all given `moves`.

        Checks `roster` first (expanding base `Rotom` to its appliance forms if needed). If no
        roster member matches (e.g. a VLM preview misread), falls back to the full Champions dex
        unless `strict_roster=True` (deterministic 6-member preview locked).
        """
        mv_set = {m for m in moves if m in self.moves}
        if not mv_set:
            return []
        excl = exclude or set()

        # 1. Check within roster first
        if roster:
            roster_hits: list[str] = []
            for sp in roster:
                if sp in excl:
                    continue
                if all(self.can_learn(sp, m) for m in mv_set):
                    roster_hits.append(sp)
                elif sp == "Rotom":
                    for rf in ("Rotom-Heat", "Rotom-Wash", "Rotom-Mow", "Rotom-Frost", "Rotom-Fan"):
                        if rf not in excl and all(self.can_learn(rf, m) for m in mv_set):
                            roster_hits.append(rf)
            if roster_hits:
                return roster_hits
            if strict_roster:
                return []

        # 2. Full Champions dex fallback (non-Mega base/regional forms)
        unseen_types: list[set[str]] = []
        if roster:
            for sp in roster:
                if sp not in excl:
                    p = self.pokemon.get(sp)
                    if p:
                        unseen_types.append(set(p.types))

        cands: list[tuple[int, str]] = []
        for sp, p in self.pokemon.items():
            if p.is_mega or sp in excl:
                continue
            if all(self.can_learn(sp, m) for m in mv_set):
                p_types = set(p.types)
                best_overlap = max((len(p_types & ut) for ut in unseen_types), default=0)
                cands.append((best_overlap, sp))
        cands.sort(key=lambda x: (-x[0], x[1]))
        return [sp for _, sp in cands]

    def resolve_mega_form(self, raw_mega_text: str, base_species: str | None = None, stone_raw: str | None = None) -> tuple[str | None, str | None]:
        """Resolve a Mega form and its Mega Stone from caption text or stone name."""
        if stone_raw:
            # Preserve explicit X/Y/Z suffix strictly (never confuse Raichunite Y with Raichunite X,
            # and normalize common Chinese OCR confusion `进化石乙` -> `进化石Z`!).
            st_fixed = re.sub(r"(进化石\s*)乙$", r"\1Z", stone_raw.strip())
            st_norm = _norm(st_fixed)
            suffix_m = re.search(r"([xyz])$", st_norm)
            want_suffix = suffix_m.group(1) if suffix_m else ""
            st = self.resolve_item(st_fixed)
            if st and st in self.mega_by_stone:
                mf = self.mega_by_stone[st]
                # Guard against fuzzy match dropping or swapping X/Y/Z suffix
                if want_suffix:
                    cand_s = _norm(st)
                    if not cand_s.endswith(want_suffix):
                        for st2, mf2 in self.mega_by_stone.items():
                            if mf2.base_species == mf.base_species and _norm(st2).endswith(want_suffix):
                                return mf2.canonical, st2
                return mf.canonical, st
        if base_species:
            p = self.pokemon.get(base_species)
            base = p.base_species if p else base_species
            megas = self.mega_by_base.get(base) or []
            if len(megas) == 1:
                return megas[0].canonical, megas[0].required_item
            if len(megas) > 1:
                q = _norm(raw_mega_text)
                suffix_m = re.search(r"([xyz])$", q)
                if suffix_m:
                    ws = suffix_m.group(1)
                    for mf in megas:
                        if _norm(mf.canonical).endswith(ws) or _norm(mf.display_zh).endswith(ws):
                            return mf.canonical, mf.required_item
                best = max(
                    ((SequenceMatcher(None, q, _norm(mf.display_zh)).ratio(), mf) for mf in megas),
                    key=lambda x: x[0],
                )
                return best[1].canonical, best[1].required_item
        resolved = self.resolve_pokemon(raw_mega_text, prefer_mega=True)
        if resolved and self.pokemon[resolved].is_mega:
            return resolved, self.pokemon[resolved].required_item
        return None, None
