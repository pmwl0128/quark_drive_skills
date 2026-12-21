#!/usr/bin/env python
"""Weighted opponent field buckets (`field_pool`) & grouped pre-match selection facts (#1 / #4).

Pure, deterministic, facts-only operator module shared across Team CLI, Bridge, Projection,
Web, and Desktop clients:
- Parses human-editable multi-team text blocks (`---` separator, optional `# Team Label x3`
  header with positive weight in `(0, 10000]`, full sets OR OTS sheets without SP OR bare species).
- Builds sanitized built-in real-team archetype buckets from the current regulation's observed
  real-team library (weighted strictly by observed frequency — never subjective tiering).
- Expands a weighted bucket into deduplicated `matchup` rows carrying `row_source="field_pool"`,
  `bucket_weight`, `bucket_teams`, and honest `spread_source` (OTS sheets missing SP explicitly
  record `meta_nature_fallback` / `meta_modal_fallback` when filled, never pretending to be
  observed player SP).
- Slices an already-computed `check_grid` + `selection` document per bucket team (zero extra NCP
  calls) to emit neutral 3-column factual rows (`broadest_coverage`, `zero_c0_floor`,
  `counter_switch`) and groups opponent teams by shared broadest-coverage lineup for offline
  Bring Sheet study.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from copy import deepcopy
from typing import Any, Callable

import checks
import matchup as _matchup_mod
import repset
import team_io
from metalink import SPREAD_TO_SPS as _SPREAD_TO_SPS
from stat_keys import ENGINE_STATS, canonical_spread

STATS = tuple(ENGINE_STATS.keys())
SP_STAT_CAP = 32
SP_TOTAL_CAP = 66
_VALID_NATURES = frozenset({
    "Hardy", "Lonely", "Brave", "Adamant", "Naughty",
    "Bold", "Docile", "Relaxed", "Impish", "Lax",
    "Timid", "Hasty", "Serious", "Jolly", "Naive",
    "Modest", "Mild", "Quiet", "Bashful", "Rash",
    "Calm", "Gentle", "Sassy", "Careful", "Quirky",
})
_NATURE_BY_CF = {n.casefold(): n for n in _VALID_NATURES}

BUCKET_MAX_TEAMS = 12
BUCKET_MAX_TEAM_MEMBERS = 6
BUCKET_MAX_WEIGHT = 10_000.0
FRONTIER_MAX_OPPS = 30
_WEIGHT_RE = re.compile(r"\s+x\s*([+-]?\d+(?:\.\d+)?)\s*$", re.IGNORECASE)
_SET_MARKER_RE = re.compile(
    r"(@|^\s*-\s|\b(?:Ability|EVs|IVs|Level|Tera Type)\s*:|\bNature\b)",
    re.IGNORECASE,
)
_GRADE_ORDER = {"C0": 0, "C1": 1, "C2": 2}


def _to_sps(spread: dict[str, Any] | None) -> dict[str, int]:
    sp = canonical_spread(spread or {})
    return {_SPREAD_TO_SPS[k]: int(sp.get(k) or 0) for k in STATS if k in _SPREAD_TO_SPS}


def _has_positive_spread(spread: Any) -> bool:
    if not isinstance(spread, dict):
        return False
    return any(isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 for v in spread.values())


def _is_bare_species_member(m: dict[str, Any]) -> bool:
    if m.get("item") or m.get("ability") or m.get("nature"):
        return False
    if m.get("moves"):
        return False
    if _has_positive_spread(m.get("spread")):
        return False
    return True


def _validate_and_clean_spread(raw_spread: Any, species: str) -> tuple[dict[str, int], bool]:
    """Validate Champions SP bounds (0..32 per stat, <=66 total) and return canonical 6-key dict."""
    if raw_spread is None:
        return {k: 0 for k in STATS}, False
    if not isinstance(raw_spread, dict):
        raise ValueError(f"{species}: spread must be an object mapping stats to integers (0..{SP_STAT_CAP})")
    # Check raw values BEFORE canonical_spread so negative / non-int / string values never slip through.
    for rk, rv in raw_spread.items():
        if rv is None:
            continue
        if isinstance(rv, bool) or not isinstance(rv, (int, float)) or not math.isfinite(float(rv)):
            raise ValueError(f"{species}: spread[{rk!r}] must be an integer in 0..{SP_STAT_CAP}")
        if int(rv) != rv:
            raise ValueError(f"{species}: spread[{rk!r}] must be an integer (got {rv!r})")
        iv = int(rv)
        if iv < 0 or iv > SP_STAT_CAP:
            raise ValueError(f"{species}: spread[{rk!r}]={iv} out of Champions SP range 0..{SP_STAT_CAP}")
    sp_norm = canonical_spread(raw_spread)
    clean = {k: int(sp_norm.get(k) or 0) for k in STATS}
    for k, v in clean.items():
        if v < 0 or v > SP_STAT_CAP:
            raise ValueError(f"{species}: spread[{k!r}]={v} out of Champions SP range 0..{SP_STAT_CAP}")
    total = sum(clean.values())
    if total > SP_TOTAL_CAP:
        raise ValueError(f"{species}: total SP {total} exceeds Champions cap {SP_TOTAL_CAP}")
    return clean, total > 0


def _clean_member_dict(raw: dict[str, Any], *, strict: bool = True) -> dict[str, Any] | None:
    species = str(raw.get("species") or "").strip()
    if not species:
        return None
    item = str(raw["item"]).strip() if isinstance(raw.get("item"), str) and raw["item"].strip() else None
    ability = str(raw["ability"]).strip() if isinstance(raw.get("ability"), str) and raw["ability"].strip() else None
    raw_nat = raw.get("nature")
    nature = str(raw_nat).strip() if isinstance(raw_nat, str) and raw_nat.strip() else None
    if nature is not None and strict:
        canon_nat = _NATURE_BY_CF.get(nature.casefold())
        # Allow non-English nature names to pass through to dex canonicalization, but reject obvious junk
        # ASCII strings that cannot be any English nature.
        if canon_nat is not None:
            nature = canon_nat
        elif nature.isascii():
            raise ValueError(f"{species}: unknown nature {nature!r}")
    raw_moves = raw.get("moves")
    if raw_moves is not None and not isinstance(raw_moves, list):
        raise ValueError(f"{species}: moves must be a list of move names")
    moves = [str(mv).strip() for mv in (raw_moves or []) if isinstance(mv, str) and mv.strip()][:4]
    spread, has_sp = _validate_and_clean_spread(raw.get("spread"), species)
    if _is_bare_species_member({"item": item, "ability": ability, "nature": nature, "moves": moves, "spread": spread}):
        return {"species": species, "spread_source": "species_only"}
    if strict and (not moves or not ability):
        missing = [k for k, ok in (("moves", bool(moves)), ("ability", bool(ability))) if not ok]
        raise ValueError(
            f"{species}: partial field_pool set missing {', '.join(missing)}; "
            f"supply species-only or an OTS/full set with moves and ability"
        )
    out: dict[str, Any] = {
        "species": species,
        "item": item,
        "ability": ability,
        "nature": nature,
        "moves": moves,
        "spread": spread,
        "spread_source": str(raw.get("spread_source") or ("stated" if has_sp else "ots_missing_sp")),
    }
    return out


def _is_bare_species_block(body: str) -> bool:
    """True when a bucket block contains only bare species names (newline/comma/slash separated)."""
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    if not lines:
        return False
    return all(_SET_MARKER_RE.search(ln) is None for ln in lines)


def parse_bucket_text(text: str, fmt: str, *, name: str = "Custom Field Bucket") -> dict[str, Any]:
    """Parse multi-team bucket text (`---` separated blocks, optional `# Label xWeight` header)."""
    if fmt not in ("single", "double"):
        raise ValueError("field_pool format must be single or double")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("field_pool text must be non-empty")

    blocks = re.split(r"(?m)^\s*-{3,}\s*$", text.replace("\r\n", "\n").replace("\r", "\n"))
    teams: list[dict[str, Any]] = []
    for raw_block in blocks:
        lines = raw_block.split("\n")
        label: str | None = None
        weight = 1.0
        body_lines: list[str] = []
        for ln in lines:
            stripped = ln.strip()
            if stripped.startswith("#") and not any(x.strip() for x in body_lines):
                hdr = stripped.lstrip("#").strip()
                wm = _WEIGHT_RE.search(hdr)
                if wm:
                    weight = float(wm.group(1))
                    hdr = hdr[: wm.start()].strip()
                if hdr:
                    label = hdr
            else:
                body_lines.append(ln)
        body = "\n".join(body_lines).strip()
        if not body:
            continue
        if not (math.isfinite(weight) and 0.0 < weight <= BUCKET_MAX_WEIGHT):
            raise ValueError(f"bucket team weight {weight} must be in (0, {BUCKET_MAX_WEIGHT}]")
        if _is_bare_species_block(body):
            tokens = [tok.strip() for tok in re.split(r"[,/、\n]+", body) if tok.strip()]
            members = [{"species": tok, "spread_source": "species_only"} for tok in tokens[:BUCKET_MAX_TEAM_MEMBERS]]
        else:
            parsed_team = team_io.parse_text(body)
            members = [
                cm for m in parsed_team.to_dict().get("pokemon", [])
                if (cm := _clean_member_dict(m, strict=True)) is not None
            ][:BUCKET_MAX_TEAM_MEMBERS]
        if not members:
            continue
        idx = len(teams) + 1
        eff_label = label or " / ".join(m["species"] for m in members[:3])
        teams.append({
            "id": f"team_{idx}",
            "label": eff_label[:80],
            "weight": float(weight),
            "pokemon": members,
        })
    if not teams:
        raise ValueError("no teams could be parsed from field_pool text")
    if len(teams) > BUCKET_MAX_TEAMS:
        raise ValueError(f"field_pool supports at most {BUCKET_MAX_TEAMS} teams (got {len(teams)})")
    return {
        "schema_version": 1,
        "name": name.strip() or "Custom Field Bucket",
        "format": fmt,
        "source": "custom",
        "teams": teams,
    }


def normalize_bucket(raw: Any, fmt: str, *, max_teams: int = BUCKET_MAX_TEAMS) -> dict[str, Any]:
    """Validate and normalize a `FieldBucket` dict or raw multi-team text."""
    if fmt not in ("single", "double"):
        raise ValueError("field_pool format must be single or double")
    if isinstance(raw, str):
        stripped = raw.lstrip("\ufeff").strip()
        if stripped.startswith("{"):
            raw = json.loads(stripped)
        else:
            return parse_bucket_text(raw, fmt)
    if not isinstance(raw, dict):
        raise ValueError("field_pool must be a JSON object or multi-team text")
    raw_fmt = raw.get("format")
    if raw_fmt is not None and raw_fmt != fmt:
        raise ValueError(f"field_pool format {raw_fmt!r} does not match battle format {fmt!r}")
    raw_teams = raw.get("teams")
    if not isinstance(raw_teams, list) or not raw_teams:
        raise ValueError("field_pool.teams must be a non-empty array")
    if len(raw_teams) > max_teams:
        raise ValueError(f"field_pool.teams accepts at most {max_teams} teams")
    teams: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_teams, 1):
        if not isinstance(entry, dict):
            raise ValueError(f"field_pool.teams[{idx - 1}] must be an object")
        w_raw = entry.get("weight", 1.0)
        if (
            isinstance(w_raw, bool)
            or not isinstance(w_raw, (int, float))
            or not math.isfinite(float(w_raw))
            or not (0.0 < float(w_raw) <= BUCKET_MAX_WEIGHT)
        ):
            raise ValueError(f"field_pool.teams[{idx - 1}].weight must be in (0, {BUCKET_MAX_WEIGHT}]")
        raw_mons = entry.get("pokemon")
        if not isinstance(raw_mons, list) or not (1 <= len(raw_mons) <= BUCKET_MAX_TEAM_MEMBERS):
            raise ValueError(f"field_pool.teams[{idx - 1}].pokemon must have 1..{BUCKET_MAX_TEAM_MEMBERS} members")
        members = [cm for m in raw_mons if isinstance(m, dict) and (cm := _clean_member_dict(m, strict=True)) is not None]
        if not members:
            raise ValueError(f"field_pool.teams[{idx - 1}] has no valid Pokemon entries")
        label = str(entry.get("label") or "").strip() or " / ".join(m["species"] for m in members[:3])
        tid = str(entry.get("id") or f"team_{idx}").strip() or f"team_{idx}"
        teams.append({
            "id": tid[:48],
            "label": label[:80],
            "weight": float(w_raw),
            "pokemon": members,
        })
    return {
        "schema_version": 1,
        "name": str(raw.get("name") or "Field Bucket").strip()[:80] or "Field Bucket",
        "format": fmt,
        "source": str(raw.get("source") or "custom"),
        "teams": teams,
    }


def build_builtin_bucket(
    fmt: str,
    rule: str | None = None,
    *,
    season: str | None = None,
    teams_override: list[dict[str, Any]] | None = None,
    max_teams: int = 10,
) -> dict[str, Any]:
    """Build a sanitized, frequency-weighted built-in field bucket from the real-team library.

    Groups observed teams by their canonical 6-species roster signature and prefers complete
    6-SP records as representatives (stripping all private provenance/authors/URLs).
    Weights are exact observed cluster counts — never subjective strength ratings.
    """
    if fmt not in ("single", "double"):
        raise ValueError("format must be single or double")
    if teams_override is not None:
        raw_teams = list(teams_override)
    else:
        try:
            if season:
                raw_teams = repset.cached_teams(fmt, season)
            elif rule:
                raw_teams = repset.cached_teams_for_rule(fmt, rule)
            else:
                raw_teams = repset.load_teams(fmt)
        except Exception:
            raw_teams = []

    clusters: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for t in raw_teams:
        mons = [m for m in (t.get("pokemon") or []) if isinstance(m, dict) and m.get("species")]
        if len(mons) != 6:
            continue
        sig = tuple(sorted(str(m["species"]) for m in mons))
        clusters.setdefault(sig, []).append(t)

    def _completeness_key(t: dict[str, Any]) -> tuple[int, int]:
        mons = t.get("pokemon") or []
        full_sp = sum(1 for m in mons if _has_positive_spread(m.get("spread")) and m.get("moves") and m.get("ability"))
        has_moves = sum(1 for m in mons if m.get("moves") and m.get("ability"))
        return (full_sp, has_moves)

    def _cluster_sort_key(kv: tuple[tuple[str, ...], list[dict[str, Any]]]) -> tuple[int, int, int, tuple[str, ...]]:
        c_sp, c_mv = max((_completeness_key(t) for t in kv[1]), default=(0, 0))
        return (-len(kv[1]), -c_sp, -c_mv, kv[0])

    ranked_sigs = sorted(clusters.items(), key=_cluster_sort_key)
    out_teams: list[dict[str, Any]] = []
    for idx, (sig, members_list) in enumerate(ranked_sigs[:max_teams], 1):
        rep = max(members_list, key=_completeness_key)
        clean_mons = []
        for m in (rep.get("pokemon") or [])[:6]:
            cm = _clean_member_dict(m, strict=False)
            if cm is not None:
                if cm.get("spread_source") == "stated":
                    cm["spread_source"] = "real_team"
                clean_mons.append(cm)
        if not clean_mons:
            continue
        label = " / ".join(m["species"] for m in clean_mons[:3])
        out_teams.append({
            "id": f"builtin_{fmt}_{idx}",
            "label": label,
            "weight": float(len(members_list)),
            "observed_count": len(members_list),
            "pokemon": clean_mons,
        })

    scope_label = season or rule or "current"
    return {
        "schema_version": 1,
        "name": f"{scope_label} {fmt.title()} Observed Field Top {len(out_teams)}",
        "format": fmt,
        "rule": rule,
        **({"season": season} if season else {}),
        "source": "builtin_real_team_archetypes",
        "total_teams_scanned": len(raw_teams),
        "unique_rosters_found": len(clusters),
        "teams": out_teams,
    }


def _set_signature(member: dict[str, Any]) -> str:
    sp = canonical_spread(member.get("spread") or {})
    key = {
        "species": member.get("species"),
        "item": member.get("item"),
        "ability": member.get("ability"),
        "nature": member.get("nature"),
        "moves": sorted(member.get("moves") or []),
        "spread": {k: int(sp.get(k) or 0) for k in STATS},
    }
    return json.dumps(key, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def expand_bucket_to_opponent_rows(
    bucket: dict[str, Any],
    *,
    meta_spread_fn: Callable[[str, str | None], tuple[dict[str, int] | None, str | None]] | None = None,
    dex_fn: Callable[[list[str]], dict[str, Any]] | None = None,
    item_fn: Callable[[list[str]], dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Flatten a weighted bucket into deduplicated matchup rows + per-team member coordinate maps.

    OTS sets (moves + ability + nature, but 0 SP) receive a meta spread fallback via
    `meta_spread_fn(species, nature) -> (spread_dict, source_tag)` with explicit disclosure;
    bare species stay un-stated so `matchup`'s `variants_fn` expands their retained builds.
    """
    teams = bucket.get("teams") or []
    def _team_weight(tm: dict[str, Any]) -> float:
        raw_w = tm.get("weight")
        return float(raw_w) if raw_w is not None else 1.0

    total_w = sum(_team_weight(t) for t in teams)
    if total_w <= 0.0:
        total_w = 1.0

    # Resolve Mega stone run-forms when dex/item providers are supplied (mirrors team._opponent_rows).
    dex_facts: dict[str, Any] = {}
    item_facts: dict[str, Any] = {}
    if dex_fn is not None:
        all_species = sorted({
            str(m["species"]) for t in teams for m in (t.get("pokemon") or [])
            if isinstance(m, dict) and m.get("species")
        })
        if all_species:
            dex_facts = dex_fn(all_species) or {}
    if item_fn is not None:
        all_items = sorted({
            str(m["item"]) for t in teams for m in (t.get("pokemon") or [])
            if isinstance(m, dict) and m.get("item")
        })
        if all_items:
            item_facts = item_fn(all_items) or {}
        if dex_fn is not None and item_facts:
            forms = sorted({
                form for info in item_facts.values()
                for form in ((info or {}).get("required_by") or [])
                if form not in dex_facts
            })
            if forms:
                dex_facts.update(dex_fn(forms) or {})

    dedup_rows: dict[str, dict[str, Any]] = {}
    dedup_sources: dict[str, set[str]] = {}
    team_refs: list[dict[str, Any]] = []

    for team in teams:
        t_id = str(team["id"])
        t_label = str(team["label"])
        t_weight = _team_weight(team)
        t_share = round(t_weight / total_w, 6)
        member_keys: list[dict[str, Any]] = []
        seen_sigs_in_team: set[str] = set()
        for raw_m in team.get("pokemon") or []:
            sp_name = str(raw_m["species"])
            is_bare = raw_m.get("spread_source") == "species_only" or _is_bare_species_member(raw_m)
            if is_bare:
                sig = f"bare::{sp_name}"
                if sig not in dedup_rows:
                    dedup_rows[sig] = {
                        "rank": None,
                        "pokemon_en": sp_name,
                        "row_source": "field_pool",
                        "bucket_weight": 0.0,
                        "bucket_teams": [],
                        "spread_source": "species_only",
                    }
                    dedup_sources[sig] = {"species_only"}
                row = dedup_rows[sig]
                if sig not in seen_sigs_in_team:
                    seen_sigs_in_team.add(sig)
                    row["bucket_weight"] = round(min(1.0, row["bucket_weight"] + t_share), 6)
                if t_label not in row["bucket_teams"]:
                    row["bucket_teams"].append(t_label)
                member_keys.append({"species": sp_name, "variant_id": None, "bare": True, "spread_source": "species_only"})
                continue

            m_copy = deepcopy(raw_m)
            spread_src = str(m_copy.get("spread_source") or "stated")
            if not _has_positive_spread(m_copy.get("spread")) and meta_spread_fn is not None:
                filled_sp, fill_tag = meta_spread_fn(sp_name, m_copy.get("nature"))
                if filled_sp and _has_positive_spread(filled_sp):
                    sp_norm = canonical_spread(filled_sp)
                    m_copy["spread"] = {k: int(sp_norm.get(k) or 0) for k in STATS}
                    spread_src = fill_tag or "meta_spread_fallback"

            sig = _set_signature(m_copy)
            if sig not in dedup_rows:
                sig_hash = hashlib.sha256(sig.encode("utf-8")).hexdigest()[:8]
                item_tag = m_copy.get("item") or "No Item"
                ab_tag = m_copy.get("ability") or ""
                vid = f"{sp_name} [{item_tag}{(' / ' + ab_tag) if ab_tag else ''} #{sig_hash}]"
                eff = (
                    _matchup_mod.effective_member(m_copy, dex_facts, item_facts)
                    if dex_facts
                    else m_copy
                )
                stated = {
                    "species": sp_name,
                    "run_form": eff.get("species") or sp_name,
                    "variant_id": vid,
                    "item": eff.get("item"),
                    "ability": eff.get("ability"),
                    "nature": eff.get("nature") or "Serious",
                    "moves": list(m_copy.get("moves") or []),
                    "sps": _to_sps(m_copy.get("spread")),
                    "coverage": 1.0,
                    "coverage_basis": "field_pool",
                    "is_modal": True,
                    "source": f"field_pool:{spread_src}",
                    "confidence": "stated" if spread_src in ("stated", "real_team") else "medium",
                    "spread_source": spread_src,
                    "note": (
                        "Explicit field-bucket set; coverage=1 describes this bucket entry."
                        if spread_src in ("stated", "real_team")
                        else f"OTS/partial field-bucket set; SP backfilled via {spread_src} (not player-stated SP)."
                    ),
                }
                dedup_rows[sig] = {
                    "rank": None,
                    "pokemon_en": sp_name,
                    "stated_set": stated,
                    "row_source": "field_pool",
                    "bucket_weight": 0.0,
                    "bucket_teams": [],
                    "spread_source": spread_src,
                }
                dedup_sources[sig] = {spread_src}
            else:
                dedup_sources[sig].add(spread_src)
                srcs = dedup_sources[sig]
                if len(srcs) > 1:
                    has_stated = bool(srcs & {"stated", "real_team"})
                    has_fallback = bool(srcs - {"stated", "real_team"})
                    if has_stated and has_fallback:
                        merged_src = "mixed_stated_and_meta_fallback"
                        dedup_rows[sig]["spread_source"] = merged_src
                        dedup_rows[sig]["stated_set"]["spread_source"] = merged_src
                        dedup_rows[sig]["stated_set"]["source"] = f"field_pool:{merged_src}"
                        dedup_rows[sig]["stated_set"]["confidence"] = "medium"
                        dedup_rows[sig]["stated_set"]["note"] = (
                            "Shared field-bucket set combining stated SP and meta-backfilled OTS entries."
                        )
            row = dedup_rows[sig]
            if sig not in seen_sigs_in_team:
                seen_sigs_in_team.add(sig)
                row["bucket_weight"] = round(min(1.0, row["bucket_weight"] + t_share), 6)
            if t_label not in row["bucket_teams"]:
                row["bucket_teams"].append(t_label)
            member_keys.append({
                "species": sp_name,
                "variant_id": row["stated_set"]["variant_id"],
                "bare": False,
                "spread_source": spread_src,
            })

        team_refs.append({
            "id": t_id,
            "label": t_label,
            "weight": t_weight,
            "weight_share": t_share,
            "species": [m["species"] for m in member_keys],
            "members": member_keys,
        })

    rows = list(dedup_rows.values())
    return rows, team_refs


def bucket_to_frontier_opponents(
    bucket: dict[str, Any],
    *,
    meta_spread_fn: Callable[[str, str | None], tuple[dict[str, int] | None, str | None]] | None = None,
    max_opps: int | None = None,
    meta_out: dict[str, Any] | None = None,
    count_ots_distinct: bool = False,
) -> list[dict[str, Any]]:
    """Convert a normalized FieldBucket into deduplicated explicit opponent dicts for tune --frontier.

    Tracks cumulative team weight per unique opponent configuration; when `max_opps` is supplied and
    exceeded, retains the highest-weight `max_opps` entries deterministically and records truncation
    metadata in `meta_out` (`total_unique_opponents`, `truncated_from`, `degraded_to_species_only`,
    `meta_backfilled_count`).

    When `count_ots_distinct=True` (used by lightweight Bridge workload pricing without meta I/O),
    distinct OTS sets without SP keep their own set signature instead of collapsing to `bare::species`.
    """
    entries: dict[str, dict[str, Any]] = {}
    weights: dict[str, float] = {}
    order: list[str] = []
    degraded_species: list[str] = []
    backfilled_sigs: set[str] = set()

    for team in bucket.get("teams") or []:
        raw_w = team.get("weight")
        t_weight = float(raw_w) if raw_w is not None else 1.0
        seen_in_team: set[str] = set()
        for raw_m in team.get("pokemon") or []:
            sp_name = str(raw_m.get("species") or "").strip()
            if not sp_name:
                continue
            is_bare = raw_m.get("spread_source") == "species_only" or _is_bare_species_member(raw_m)
            if is_bare:
                sig = f"bare::{sp_name}"
                if sig not in entries:
                    entries[sig] = {"species": sp_name}
                    weights[sig] = 0.0
                    order.append(sig)
                if sig not in seen_in_team:
                    seen_in_team.add(sig)
                    weights[sig] += t_weight
                continue
            m_copy = deepcopy(raw_m)
            was_backfilled = False
            if not _has_positive_spread(m_copy.get("spread")) and meta_spread_fn is not None:
                filled_sp, _ = meta_spread_fn(sp_name, m_copy.get("nature"))
                if filled_sp and _has_positive_spread(filled_sp):
                    sp_norm = canonical_spread(filled_sp)
                    m_copy["spread"] = {k: int(sp_norm.get(k) or 0) for k in STATS}
                    was_backfilled = True
            has_moves = bool(m_copy.get("moves"))
            has_ab = bool(m_copy.get("ability"))
            has_nat = bool(m_copy.get("nature"))
            has_sp = _has_positive_spread(m_copy.get("spread"))
            # Explicit frontier entries require moves + ability + nature + spread; degrade partial OTS
            # sets without a meta fallback to species-only (retained cache lookup) instead of failing.
            if not (has_moves and has_ab and has_nat and has_sp):
                if count_ots_distinct and has_moves and has_ab:
                    sig = f"ots::{_set_signature(m_copy)}"
                    if sig not in entries:
                        entries[sig] = {"species": sp_name}
                        weights[sig] = 0.0
                        order.append(sig)
                    if sig not in seen_in_team:
                        seen_in_team.add(sig)
                        weights[sig] += t_weight
                    continue
                sig = f"bare::{sp_name}"
                if sp_name not in degraded_species:
                    degraded_species.append(sp_name)
                if sig not in entries:
                    entries[sig] = {"species": sp_name}
                    weights[sig] = 0.0
                    order.append(sig)
                if sig not in seen_in_team:
                    seen_in_team.add(sig)
                    weights[sig] += t_weight
                continue
            sig = _set_signature(m_copy)
            if was_backfilled:
                backfilled_sigs.add(sig)
            if sig not in entries:
                entry: dict[str, Any] = {"species": sp_name}
                for k in ("item", "ability", "nature"):
                    if m_copy.get(k):
                        entry[k] = m_copy[k]
                entry["moves"] = list(m_copy["moves"])
                sp_norm = canonical_spread(m_copy["spread"])
                entry["spread"] = {k: int(sp_norm.get(k) or 0) for k in STATS}
                entries[sig] = entry
                weights[sig] = 0.0
                order.append(sig)
            if sig not in seen_in_team:
                seen_in_team.add(sig)
                weights[sig] += t_weight

    total_unique = len(order)
    order_idx = {sig: i for i, sig in enumerate(order)}
    chosen_sigs = list(order)
    truncated_from: int | None = None
    if max_opps is not None and max_opps > 0 and total_unique > max_opps:
        chosen_sigs = sorted(order, key=lambda s: (-weights[s], order_idx[s]))[:max_opps]
        truncated_from = total_unique

    if meta_out is not None:
        meta_out["total_unique_opponents"] = total_unique
        if truncated_from is not None:
            meta_out["truncated_from"] = truncated_from
        if degraded_species:
            meta_out["degraded_to_species_only"] = degraded_species
        backfilled_chosen = sum(1 for s in chosen_sigs if s in backfilled_sigs)
        if backfilled_chosen > 0:
            meta_out["meta_backfilled_count"] = backfilled_chosen
    return [entries[s] for s in chosen_sigs]


def _combo_eval_against_cells(
    combo: dict[str, Any],
    team_member_rows: list[dict[str, Any]],
    grid_by_slot: dict[int, list[dict[str, Any]]],
) -> dict[str, Any]:
    """Evaluate one legal selection combo against one opponent bucket team using existing grid cells."""
    slots = combo.get("member_slots") or []
    wanted_variants = {m["variant_id"] for m in team_member_rows if m.get("variant_id")}
    wanted_bare_species = {m["species"] for m in team_member_rows if m.get("bare")}
    sub_rows: list[dict[str, Any]] = []
    for s_idx in slots:
        for row in grid_by_slot.get(s_idx, ()):
            sub_cells = [
                c for c in (row.get("cells") or [])
                if (c.get("opponent_variant") in wanted_variants)
                or (
                    c.get("opponent") in wanted_bare_species
                    and c.get("spread_source") in (None, "species_only")
                )
            ]
            if sub_cells:
                sub_rows.append({**row, "cells": sub_cells})
    if not sub_rows:
        return {
            "c2": 0, "c1": 0, "c0": 0,
            "opponents_evaluated": 0,
            "calculation_complete": False,
            "incomplete_opponents": sorted({m["species"] for m in team_member_rows if m.get("species")}),
            "holes": [],
            "by_opponent": {},
        }
    cov = checks.coverage_summary(sub_rows)
    dist = cov.get("grade_distribution") or {}
    expected_species = {m["species"] for m in team_member_rows if m.get("species")}
    by_opp = {}
    holes: list[dict[str, str]] = []
    incomplete_opps: list[str] = []
    for entry in cov.get("by_opponent") or []:
        opp = str(entry.get("opponent") or "")
        if not opp:
            continue
        if entry.get("calculation_complete") is False:
            incomplete_opps.append(opp)
        grade = (entry.get("observed_floor") or {}).get("grade")
        if grade:
            by_opp[opp] = grade
            if grade in ("C0", "C1"):
                holes.append({"opponent": opp, "floor": grade})
        else:
            if opp not in incomplete_opps:
                incomplete_opps.append(opp)
    for sp in sorted(expected_species):
        if sp not in by_opp and sp not in incomplete_opps:
            incomplete_opps.append(sp)
    return {
        "c2": int(dist.get("C2", 0)),
        "c1": int(dist.get("C1", 0)),
        "c0": int(dist.get("C0", 0)),
        "opponents_evaluated": len(by_opp),
        "calculation_complete": len(incomplete_opps) == 0 and len(by_opp) >= len(expected_species) and len(by_opp) > 0,
        "incomplete_opponents": incomplete_opps,
        "holes": holes,
        "by_opponent": by_opp,
    }


def _combo_eligible(c: dict[str, Any]) -> bool:
    """Honest selection eligibility: legal pick size, verified Mega branch, and passes active filters."""
    if not isinstance(c, dict):
        return False
    if c.get("legal_pick_complete", True) is False:
        return False
    if c.get("multiple_mega_brought"):
        return False
    cov = c.get("check_coverage")
    if isinstance(cov, dict) and cov.get("calculation_verified") is False:
        return False
    fr = c.get("filter_result")
    if isinstance(fr, dict) and fr.get("passed") is False:
        return False
    return True


def summarize_field_selection(
    bucket: dict[str, Any],
    team_refs: list[dict[str, Any]],
    selection_doc: dict[str, Any] | None,
    check_grid: list[dict[str, Any]],
) -> dict[str, Any]:
    """Produce neutral 3-column per-team selection facts + grouped-by-lineup Bring Sheet view.

    Strictly FACTS ONLY (zero evaluative keys: no `recommended`, `best`, `score`, or `win_rate`).
    Uses already-computed `check_grid` cells (0 extra NCP calls).
    """
    combos = list((selection_doc or {}).get("combos") or [])
    legal_combos = [c for c in combos if _combo_eligible(c)]

    grid_by_slot: dict[int, list[dict[str, Any]]] = {}
    for idx, row in enumerate(check_grid):
        s_idx = row.get("source_index")
        key = s_idx if isinstance(s_idx, int) and not isinstance(s_idx, bool) else idx
        grid_by_slot.setdefault(key, []).append(row)

    per_team: list[dict[str, Any]] = []
    groups_map: dict[tuple[str, ...], list[dict[str, Any]]] = {}

    for tref in team_refs:
        evals: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for c in legal_combos:
            ev = _combo_eval_against_cells(c, tref["members"], grid_by_slot)
            evals.append((c, ev))

        if not evals:
            has_filter = isinstance((selection_doc or {}).get("filter_summary"), dict)
            row_entry = {
                "team_id": tref["id"],
                "label": tref["label"],
                "weight": tref["weight"],
                "weight_share": tref["weight_share"],
                "species": tref["species"],
                "member_variants": [m["variant_id"] for m in tref["members"] if m.get("variant_id")],
                "bare_species": [m["species"] for m in tref["members"] if m.get("bare")],
                "broadest_coverage": None,
                "zero_c0_floor": None,
                "counter_switch": {
                    "needed": False,
                    "reason": "no_matching_combos" if has_filter else "no_verified_legal_combos",
                },
            }
            per_team.append(row_entry)
            continue

        # 1. Broadest static coverage: fewest C0s, then most C2s, then most C1s; neutral alphabetical tie-break
        def _cov_key(item: tuple[dict[str, Any], dict[str, Any]]) -> tuple[int, int, int, int, tuple[str, ...]]:
            c, ev = item
            return (0 if ev["calculation_complete"] else 1, ev["c0"], -ev["c2"], -ev["c1"], tuple(c["members"]))

        evals_sorted = sorted(evals, key=_cov_key)
        top_c, top_ev = evals_sorted[0]
        top_tuple = (top_ev["calculation_complete"], top_ev["c0"], top_ev["c2"], top_ev["c1"])
        tied_count = sum(
            1 for _, ev in evals_sorted
            if (ev["calculation_complete"], ev["c0"], ev["c2"], ev["c1"]) == top_tuple
        )
        broadest = {
            "lineup_id": top_c.get("lineup_id"),
            "members": list(top_c["members"]),
            "c2": top_ev["c2"],
            "c1": top_ev["c1"],
            "c0": top_ev["c0"],
            "opponents_evaluated": top_ev["opponents_evaluated"],
            "calculation_complete": top_ev["calculation_complete"],
            **({"incomplete_opponents": top_ev["incomplete_opponents"]} if top_ev["incomplete_opponents"] else {}),
            "holes": top_ev["holes"],
            "tied_count": tied_count,
        }

        # 2. Zero-C0 floor lineup (requires verified COMPLETE calculation over all opponents in this team)
        zero_c0_cands = [
            (c, ev) for c, ev in evals_sorted
            if ev["c0"] == 0 and ev["opponents_evaluated"] > 0 and ev["calculation_complete"]
        ]
        if zero_c0_cands:
            # Prefer fewest C1 holes as well (all C2 > some C1), deterministic alphabetical tie-break
            z_sorted = sorted(zero_c0_cands, key=lambda it: (it[1]["c1"], -it[1]["c2"], tuple(it[0]["members"])))
            zc, zev = z_sorted[0]
            zero_c0 = {
                "available": True,
                "same_as_broadest": list(zc["members"]) == broadest["members"],
                "lineup_id": zc.get("lineup_id"),
                "members": list(zc["members"]),
                "c2": zev["c2"],
                "c1": zev["c1"],
                "c0": zev["c0"],
                "holes": zev["holes"],
            }
        else:
            zero_c0 = {
                "available": False,
                "same_as_broadest": False,
                "members": [],
                "min_c0_observed": top_ev["c0"],
                "holes": top_ev["holes"],
            }

        # 3. Counter-switch alternative: if broadest has any C0/C1 hole, find a distinct combo that
        # raises the static CHECK grade on the most severe weak opponent of this team.
        if not top_ev["holes"]:
            counter_switch: dict[str, Any] = {"needed": False}
        else:
            sorted_holes = sorted(top_ev["holes"], key=lambda h: (_GRADE_ORDER.get(h["floor"], 0), h["opponent"]))
            target_hole = sorted_holes[0]
            tgt_opp = target_hole["opponent"]
            base_grade = target_hole["floor"]
            base_g_num = _GRADE_ORDER.get(base_grade, 0)
            alt_cands = [
                (c, ev) for c, ev in evals_sorted
                if list(c["members"]) != broadest["members"]
                and _GRADE_ORDER.get(ev["by_opponent"].get(tgt_opp, "C0"), 0) > base_g_num
            ]
            if alt_cands:
                alt_sorted = sorted(
                    alt_cands,
                    key=lambda it: (
                        -_GRADE_ORDER.get(it[1]["by_opponent"].get(tgt_opp, "C0"), 0),
                        it[1]["c0"],
                        -it[1]["c2"],
                        tuple(it[0]["members"]),
                    ),
                )
                ac, aev = alt_sorted[0]
                counter_switch = {
                    "needed": True,
                    "available": True,
                    "trigger_opponent": tgt_opp,
                    "baseline_grade": base_grade,
                    "switch_grade": aev["by_opponent"].get(tgt_opp),
                    "lineup_id": ac.get("lineup_id"),
                    "members": list(ac["members"]),
                    "c2": aev["c2"],
                    "c1": aev["c1"],
                    "c0": aev["c0"],
                    "holes": aev["holes"],
                }
            else:
                counter_switch = {
                    "needed": True,
                    "available": False,
                    "trigger_opponent": tgt_opp,
                    "baseline_grade": base_grade,
                }

        row_entry = {
            "team_id": tref["id"],
            "label": tref["label"],
            "weight": tref["weight"],
            "weight_share": tref["weight_share"],
            "species": tref["species"],
            "member_variants": [m["variant_id"] for m in tref["members"] if m.get("variant_id")],
            "bare_species": [m["species"] for m in tref["members"] if m.get("bare")],
            "broadest_coverage": broadest,
            "zero_c0_floor": zero_c0,
            "counter_switch": counter_switch,
        }
        per_team.append(row_entry)
        groups_map.setdefault(tuple(broadest["members"]), []).append(row_entry)

    grouped_by_lineup = []
    for members_key, group_rows in sorted(
        groups_map.items(),
        key=lambda kv: (-sum(r["weight_share"] for r in kv[1]), -len(kv[1]), kv[0]),
    ):
        grouped_by_lineup.append({
            "lineup_members": list(members_key),
            "team_count": len(group_rows),
            "weight_share_sum": round(sum(r["weight_share"] for r in group_rows), 4),
            "teams": [
                {
                    "team_id": r["team_id"],
                    "label": r["label"],
                    "weight": r["weight"],
                    "weight_share": r["weight_share"],
                    "species": r["species"],
                    "broadest_coverage": r["broadest_coverage"],
                    "zero_c0_floor": r["zero_c0_floor"],
                    "counter_switch": r["counter_switch"],
                }
                for r in group_rows
            ],
        })

    return {
        "schema_version": 1,
        "bucket_name": bucket.get("name"),
        "bucket_source": bucket.get("source"),
        "format": bucket.get("format"),
        "team_count": len(per_team),
        "per_team": per_team,
        "grouped_by_lineup": grouped_by_lineup,
        "note": "Static 1v1 CHECK coverage sliced per field-bucket team over one battery (0 extra NCP). "
                "Lineup columns report neutral coverage counts and witnesses, never lead order or win rates.",
    }


def selection_three_column_summary(selection_doc: dict[str, Any] | None) -> dict[str, Any] | None:
    """Synthesize neutral 3-column lineup highlights (`broadest_coverage`, `zero_c0_floor`,
    `counter_switch`) from an existing `selection` document when no `field_plan` is present.

    Strictly FACTS ONLY (0 extra NCP; alphabetical deterministic tie-break).
    """
    if not isinstance(selection_doc, dict):
        return None
    combos = [
        c for c in (selection_doc.get("combos") or [])
        if _combo_eligible(c) and isinstance(c.get("check_coverage"), dict)
    ]
    if not combos:
        return None

    def _stats(c: dict[str, Any]) -> dict[str, Any]:
        cov = c.get("check_coverage") or {}
        dist = cov.get("grade_distribution") or {}
        by_opp: dict[str, str] = {}
        holes: list[dict[str, str]] = []
        incomplete_opps: list[str] = []
        for entry in cov.get("by_opponent") or []:
            if not isinstance(entry, dict) or not entry.get("opponent"):
                continue
            opp = str(entry["opponent"])
            if entry.get("calculation_complete") is False:
                incomplete_opps.append(opp)
            grade = (entry.get("observed_floor") or {}).get("grade")
            if grade:
                by_opp[opp] = grade
                if grade in ("C0", "C1"):
                    holes.append({"opponent": opp, "floor": grade})
            elif opp not in incomplete_opps:
                incomplete_opps.append(opp)
        if not holes:
            for h in cov.get("holes") or []:
                if isinstance(h, dict) and h.get("opponent"):
                    fl = (h.get("observed_floor") or {}).get("grade") or h.get("floor") or "C0"
                    holes.append({"opponent": str(h["opponent"]), "floor": str(fl)})
        opps_eval = len(by_opp) or (int(dist.get("C2", 0)) + int(dist.get("C1", 0)) + int(dist.get("C0", 0)))
        calc_complete = (
            len(incomplete_opps) == 0
            and opps_eval > 0
            and cov.get("calculation_verified") is not False
        )
        return {
            "c2": int(dist.get("C2", 0)),
            "c1": int(dist.get("C1", 0)),
            "c0": int(dist.get("C0", 0)),
            "opponents_evaluated": opps_eval,
            "calculation_complete": calc_complete,
            "incomplete_opponents": incomplete_opps,
            "holes": holes,
            "by_opponent": by_opp,
        }

    evals = [(c, _stats(c)) for c in combos]
    evals_sorted = sorted(
        evals,
        key=lambda it: (0 if it[1]["calculation_complete"] else 1, it[1]["c0"], -it[1]["c2"], -it[1]["c1"], tuple(it[0].get("members") or ())),
    )
    top_c, top_ev = evals_sorted[0]
    top_tuple = (top_ev["calculation_complete"], top_ev["c0"], top_ev["c2"], top_ev["c1"])
    tied_count = sum(
        1 for _, ev in evals_sorted
        if (ev["calculation_complete"], ev["c0"], ev["c2"], ev["c1"]) == top_tuple
    )
    broadest = {
        "lineup_id": top_c.get("lineup_id"),
        "members": list(top_c.get("members") or []),
        "c2": top_ev["c2"],
        "c1": top_ev["c1"],
        "c0": top_ev["c0"],
        "opponents_evaluated": top_ev["opponents_evaluated"],
        "calculation_complete": top_ev["calculation_complete"],
        "holes": top_ev["holes"],
        "tied_count": tied_count,
    }

    zero_c0_cands = [
        (c, ev) for c, ev in evals_sorted
        if ev["c0"] == 0 and ev["opponents_evaluated"] > 0 and ev["calculation_complete"]
    ]
    if zero_c0_cands:
        z_sorted = sorted(zero_c0_cands, key=lambda it: (it[1]["c1"], -it[1]["c2"], tuple(it[0].get("members") or ())))
        zc, zev = z_sorted[0]
        zero_c0: dict[str, Any] = {
            "available": True,
            "same_as_broadest": list(zc.get("members") or []) == broadest["members"],
            "lineup_id": zc.get("lineup_id"),
            "members": list(zc.get("members") or []),
            "c2": zev["c2"],
            "c1": zev["c1"],
            "c0": zev["c0"],
            "holes": zev["holes"],
        }
    else:
        zero_c0 = {
            "available": False,
            "same_as_broadest": False,
            "members": [],
            "min_c0_observed": top_ev["c0"],
            "holes": top_ev["holes"],
        }

    if not top_ev["holes"]:
        counter_switch: dict[str, Any] = {"needed": False}
    else:
        sorted_holes = sorted(top_ev["holes"], key=lambda h: (_GRADE_ORDER.get(h["floor"], 0), h["opponent"]))
        target_hole = sorted_holes[0]
        tgt_opp = target_hole["opponent"]
        base_grade = target_hole["floor"]
        base_g_num = _GRADE_ORDER.get(base_grade, 0)
        alt_cands = [
            (c, ev) for c, ev in evals_sorted
            if list(c.get("members") or []) != broadest["members"]
            and _GRADE_ORDER.get(ev["by_opponent"].get(tgt_opp, "C0"), 0) > base_g_num
        ]
        if alt_cands:
            alt_sorted = sorted(
                alt_cands,
                key=lambda it: (
                    -_GRADE_ORDER.get(it[1]["by_opponent"].get(tgt_opp, "C0"), 0),
                    it[1]["c0"],
                    -it[1]["c2"],
                    tuple(it[0].get("members") or ()),
                ),
            )
            ac, aev = alt_sorted[0]
            counter_switch = {
                "needed": True,
                "available": True,
                "trigger_opponent": tgt_opp,
                "baseline_grade": base_grade,
                "switch_grade": aev["by_opponent"].get(tgt_opp),
                "lineup_id": ac.get("lineup_id"),
                "members": list(ac.get("members") or []),
                "c2": aev["c2"],
                "c1": aev["c1"],
                "c0": aev["c0"],
                "holes": aev["holes"],
            }
        else:
            counter_switch = {
                "needed": True,
                "available": False,
                "trigger_opponent": tgt_opp,
                "baseline_grade": base_grade,
            }

    return {
        "broadest_coverage": broadest,
        "zero_c0_floor": zero_c0,
        "counter_switch": counter_switch,
    }
