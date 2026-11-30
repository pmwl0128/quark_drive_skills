"""In-memory inverted index over the current-rule real-team library and current meta snapshot.

Designed for millisecond-level conditional queries during turn-by-turn battle replay deduction
without ever spawning per-turn `team.py` subprocesses or re-scanning ~36 MB JSONL partitions.
"""
from __future__ import annotations

import hashlib
import json
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..paths import META_DATA, SKILLS_ROOT
from .dex_runtime import DexRuntime, get_dex_runtime

_TEAM_SCRIPTS = SKILLS_ROOT / "pokemon-champions-team/scripts"
_TEAM_DATA = SKILLS_ROOT / "pokemon-champions-team/data/teams"
_STAT_ALIAS = {"hp": "hp", "atk": "atk", "at": "atk", "def": "def", "df": "def",
               "spa": "spa", "sa": "spa", "spd": "spd", "sd": "spd", "spe": "spe", "sp": "spe"}


def _import_team_modules():
    if str(_TEAM_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(_TEAM_SCRIPTS))
    import repset  # type: ignore[import-not-found]
    import teamid  # type: ignore[import-not-found]
    return repset, teamid


def _normalize_spread(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict) or not raw:
        return None
    out: dict[str, int] = {}
    for k, v in raw.items():
        canon = _STAT_ALIAS.get(str(k))
        if not canon or isinstance(v, bool):
            continue
        try:
            iv = int(v)
        except (TypeError, ValueError):
            continue
        if not 0 <= iv <= 32:
            return None
        out[canon] = iv
    if not out or sum(out.values()) > 66:
        return None
    return {s: out.get(s, 0) for s in ("hp", "atk", "def", "spa", "spd", "spe")}


@dataclass(frozen=True)
class IndexedMember:
    species: str
    battle_form: str
    base_species: str
    item: str | None
    ability: str | None
    nature: str | None
    moves: tuple[str, ...]
    spread: dict[str, int] | None
    completeness: str | None
    template_eligible: bool
    moves_set: frozenset[str] = frozenset()
    is_mega: bool = False


@dataclass(frozen=True)
class IndexedTeam:
    team_id: str
    season: str | None
    rule: str | None
    fetched_at: str | None
    performance: dict[str, Any] | None
    base_species_set: frozenset[str]
    battle_form_set: frozenset[str]
    members: tuple[IndexedMember, ...]


@dataclass(frozen=True)
class MetaSpeciesPrior:
    species: str
    rank: int | None
    usage_pct: float | None
    updated_at: str | None
    moves: tuple[tuple[str, float], ...]
    items: tuple[tuple[str, float], ...]
    abilities: tuple[tuple[str, float], ...]
    natures: tuple[tuple[str, float], ...]
    spreads: tuple[tuple[dict[str, int], float], ...]
    partners: tuple[tuple[str, int], ...]
    inference_prior: dict[str, Any]


class FormatReplayIndex:
    """Read-only in-memory index for one `(rule, season, format)` combination."""

    def __init__(
        self,
        *,
        fmt: str,
        season: str,
        rule: str,
        as_of: str | None,
        pool_token: tuple[Any, ...],
        source_fingerprints: dict[str, str],
        teams: list[IndexedTeam],
        meta_priors: dict[str, MetaSpeciesPrior],
    ) -> None:
        self.format = fmt
        self.season = season
        self.rule = rule
        self.as_of = as_of
        self.pool_token = pool_token
        self.source_fingerprints = source_fingerprints
        self.teams: tuple[IndexedTeam, ...] = tuple(teams)
        self.meta_priors = meta_priors

        by_base: dict[str, list[int]] = {}
        by_form: dict[str, list[tuple[int, int]]] = {}
        for t_idx, team in enumerate(self.teams):
            seen_base: set[str] = set()
            for m_idx, member in enumerate(team.members):
                if member.base_species not in seen_base:
                    by_base.setdefault(member.base_species, []).append(t_idx)
                    seen_base.add(member.base_species)
                by_form.setdefault(member.battle_form, []).append((t_idx, m_idx))
        self.by_base_species: dict[str, tuple[int, ...]] = {k: tuple(v) for k, v in by_base.items()}
        self.by_battle_form: dict[str, tuple[tuple[int, int], ...]] = {k: tuple(v) for k, v in by_form.items()}

    def meta_prior_for(self, species: str, dex: DexRuntime) -> MetaSpeciesPrior | None:
        """Look up meta details by exact species, falling back to base_species for Mega forms."""
        hit = self.meta_priors.get(species)
        if hit is not None:
            return hit
        base = dex.base_species_of(species)
        return self.meta_priors.get(base)


def _current_authority() -> tuple[str, str, str | None]:
    doc = json.loads((META_DATA / "current.json").read_text(encoding="utf-8"))
    cur = doc.get("current") or {}
    season, rule = cur.get("season"), cur.get("rule")
    if not season or not rule:
        raise RuntimeError("meta current.json is missing current.season or current.rule")
    season_meta = (doc.get("seasons") or {}).get(season) or {}
    as_of = season_meta.get("updated_at")
    return str(season), str(rule), str(as_of) if as_of else None


def _file_sha256(paths: list[Path]) -> str:
    h = hashlib.sha256()
    for p in sorted(paths, key=lambda item: item.name):
        if p.is_file():
            h.update(p.name.encode("utf-8"))
            h.update(b"\0")
            h.update(p.read_bytes())
    return h.hexdigest()


def _parse_meta_panel(
    rows: list[dict[str, Any]],
    kind: str,
    dex: DexRuntime,
) -> tuple[tuple[str, float], ...]:
    out: list[tuple[str, float]] = []
    seen: set[str] = set()
    for row in rows:
        pct = row.get("percentage")
        if pct is None or isinstance(pct, bool):
            continue
        try:
            fpct = float(pct)
        except (TypeError, ValueError):
            continue
        raw_name = row.get("name_ja") or row.get("name") or row.get("key")
        if not isinstance(raw_name, str) or not raw_name.strip():
            continue
        canon = dex.resolve_canonical(kind, raw_name, fuzzy=False)
        if not canon and row.get("name") and row.get("name") != raw_name:
            canon = dex.resolve_canonical(kind, str(row["name"]), fuzzy=False)
        if not canon or canon in seen:
            continue
        seen.add(canon)
        out.append((canon, fpct))
    return tuple(out)


def _build_inference_prior_doc(
    *,
    species: str,
    base_species: str,
    fmt: str,
    season: str,
    rule: str,
    updated_at: str,
    items: tuple[tuple[str, float], ...],
    abilities: tuple[tuple[str, float], ...],
    natures: tuple[tuple[str, float], ...],
) -> dict[str, Any]:
    def cut(rows: tuple[tuple[str, float], ...]) -> list[dict[str, Any]]:
        out = []
        for idx, (name, pct) in enumerate(rows[:10], start=1):
            if pct >= 1.0:
                out.append({"name": name, "percentage": pct, "rank": idx})
        return out

    return {
        "schema": "inference_prior.v1",
        "pokemon": species,
        "base_species": base_species,
        "format": fmt,
        "season": season,
        "rule": rule,
        "updated_at": updated_at,
        "source": "in_game_species_detail",
        "panel_limit": 10,
        "min_percentage": 1,
        "panels": {
            "natures": cut(natures),
            "items": cut(items),
            "abilities": cut(abilities),
        },
    }


def _load_meta_priors(fmt: str, season: str, rule: str, dex: DexRuntime) -> tuple[dict[str, MetaSpeciesPrior], str]:
    ranking_file = META_DATA / f"ranking_{season}_{fmt}.json"
    details_file = META_DATA / f"details_{season}_{fmt}.json"
    meta_fp = _file_sha256([ranking_file, details_file])

    rank_map: dict[str, tuple[int | None, float | None]] = {}
    if ranking_file.is_file():
        rdoc = json.loads(ranking_file.read_text(encoding="utf-8"))
        for row in rdoc.get("rows") or []:
            en = row.get("pokemon_en") or row.get("pokemon")
            if isinstance(en, str):
                canon = dex.resolve_canonical("pokemon", en, fuzzy=False) or en
                rank_map[canon] = (
                    int(row["rank"]) if row.get("rank") is not None else None,
                    float(row["usage_pct"]) if row.get("usage_pct") is not None else None,
                )

    priors: dict[str, MetaSpeciesPrior] = {}
    if details_file.is_file():
        ddoc = json.loads(details_file.read_text(encoding="utf-8"))
        updated_at = str(ddoc.get("updated_at") or "1970-01-01T00:00:00+00:00")
        for row in ddoc.get("rows") or []:
            en = row.get("pokemon_en") or row.get("pokemon")
            if not isinstance(en, str):
                continue
            canon = dex.resolve_canonical("pokemon", en, fuzzy=False) or en
            panels = row.get("panels") or {}
            moves = _parse_meta_panel(panels.get("moves") or [], "move", dex)
            items = _parse_meta_panel(panels.get("items") or [], "item", dex)
            abilities = _parse_meta_panel(panels.get("abilities") or [], "ability", dex)
            natures = _parse_meta_panel(panels.get("natures") or [], "nature", dex)
            spreads: list[tuple[dict[str, int], float]] = []
            for srow in panels.get("spreads") or []:
                sp = _normalize_spread(srow)
                pct = srow.get("percentage")
                if sp is not None and pct is not None:
                    try:
                        spreads.append((sp, float(pct)))
                    except (TypeError, ValueError):
                        pass
            partners: list[tuple[str, int]] = []
            for prow in panels.get("partners") or []:
                pname = prow.get("name_ja") or prow.get("name")
                prank = prow.get("rank")
                if isinstance(pname, str) and prank is not None:
                    pcanon = dex.resolve_canonical("pokemon", pname, fuzzy=False)
                    if pcanon:
                        partners.append((pcanon, int(prank)))
            rank, usage = rank_map.get(canon, (row.get("rank"), None))
            inf_prior = _build_inference_prior_doc(
                species=canon,
                base_species=dex.base_species_of(canon),
                fmt=fmt,
                season=season,
                rule=rule,
                updated_at=updated_at,
                items=items,
                abilities=abilities,
                natures=natures,
            )
            priors[canon] = MetaSpeciesPrior(
                species=canon,
                rank=int(rank) if rank is not None else None,
                usage_pct=usage,
                updated_at=updated_at,
                moves=moves,
                items=items,
                abilities=abilities,
                natures=natures,
                spreads=tuple(spreads),
                partners=tuple(partners),
                inference_prior=inf_prior,
            )
    return priors, meta_fp


def build_format_index(fmt: str, *, dex: DexRuntime | None = None) -> FormatReplayIndex:
    if fmt not in ("single", "double"):
        raise ValueError(f"unsupported format: {fmt!r}")
    dex = dex or get_dex_runtime()
    repset, teamid = _import_team_modules()
    season, rule, as_of = _current_authority()
    team_dir = repset.data_dir()
    token = repset.pool_token(team_dir, fmt, rule)
    raw_teams = repset.load_teams_for_rule(fmt, rule)

    partition_files = sorted(team_dir.glob(f"*_{fmt}.jsonl"))
    team_fp = _file_sha256(partition_files)
    meta_priors, meta_fp = _load_meta_priors(fmt, season, rule, dex)

    indexed: list[IndexedTeam] = []
    for raw in raw_teams:
        raw_mons = raw.get("pokemon") or []
        if not raw_mons:
            continue
        any_item = any(bool(m.get("item")) for m in raw_mons if isinstance(m, dict))
        members: list[IndexedMember] = []
        bases: set[str] = set()
        forms: set[str] = set()
        for m in raw_mons:
            if not isinstance(m, dict):
                continue
            sp = m.get("species")
            if not isinstance(sp, str) or not sp:
                continue
            item = str(m["item"]) if m.get("item") else None
            battle_form = dex.effective_battle_form(sp, item)
            base_sp = dex.base_species_of(battle_form)
            ability = str(m["ability"]) if m.get("ability") else None
            # When registered as base+stone, project Mega's unique battle ability if dex knows it.
            bf_fact = dex.pokemon(battle_form)
            if bf_fact and bf_fact.is_mega and len(bf_fact.abilities) == 1:
                ability = bf_fact.abilities[0]
            nature = str(m["nature"]) if m.get("nature") else None
            moves = tuple(str(mv) for mv in (m.get("moves") or []) if isinstance(mv, str) and mv)[:4]
            spread = _normalize_spread(m.get("spread"))
            comp = str(m["completeness"]) if m.get("completeness") else None
            eligible = (
                comp in ("observed_full_set", "extracted_set", None)
                and bool(ability and nature and moves)
                and any_item
            )
            members.append(IndexedMember(
                species=sp,
                battle_form=battle_form,
                base_species=base_sp,
                item=item,
                ability=ability,
                nature=nature,
                moves=moves,
                spread=spread,
                completeness=comp,
                template_eligible=eligible,
                moves_set=frozenset(moves),
                is_mega=bool(bf_fact and bf_fact.is_mega),
            ))
            bases.add(base_sp)
            forms.add(battle_form)
        if not members:
            continue
        prov = raw.get("provenance") or {}
        indexed.append(IndexedTeam(
            team_id=teamid.compute_id(raw),
            season=raw.get("season"),
            rule=raw.get("rule"),
            fetched_at=prov.get("fetched_at"),
            performance=prov.get("performance"),
            base_species_set=frozenset(bases),
            battle_form_set=frozenset(forms),
            members=tuple(members),
        ))

    return FormatReplayIndex(
        fmt=fmt,
        season=season,
        rule=rule,
        as_of=as_of,
        pool_token=token,
        source_fingerprints={"meta": meta_fp, "teamLibrary": team_fp},
        teams=indexed,
        meta_priors=meta_priors,
    )


class ReplayIndexManager:
    """Thread-safe lazy cache for current-rule single/double indexes with authority refresh."""

    def __init__(self, dex: DexRuntime | None = None) -> None:
        self._dex = dex or get_dex_runtime()
        self._lock = threading.RLock()
        self._cache: dict[str, FormatReplayIndex] = {}

    def get(self, fmt: str) -> FormatReplayIndex:
        repset, _ = _import_team_modules()
        season, rule, _ = _current_authority()
        token = repset.pool_token(repset.data_dir(), fmt, rule)
        with self._lock:
            existing = self._cache.get(fmt)
            if existing is not None and existing.season == season and existing.rule == rule and existing.pool_token == token:
                return existing
            built = build_format_index(fmt, dex=self._dex)
            self._cache[fmt] = built
            return built

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()


_DEFAULT_MANAGER: ReplayIndexManager | None = None
_MANAGER_LOCK = threading.Lock()


def get_index_manager() -> ReplayIndexManager:
    global _DEFAULT_MANAGER
    with _MANAGER_LOCK:
        if _DEFAULT_MANAGER is None:
            _DEFAULT_MANAGER = ReplayIndexManager()
        return _DEFAULT_MANAGER
