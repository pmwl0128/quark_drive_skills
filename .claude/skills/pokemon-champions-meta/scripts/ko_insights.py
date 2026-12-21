#!/usr/bin/env python
"""Bidirectional KO x Usage Exposure & Lethal Move Profile analysis (`observed_ko_relation.v1`).

Pure, deterministic, offline, FACTS-ONLY operator over shipped `ko_<season>_<format>.json` and
`ranking_<season>_<format>.json` snapshots.

What this module computes (and refuses to fabricate):
  1. Bidirectional 4-tuple for every opponent appearing in a species' `ko_targets` or `koed_by`:
     `(ko_targets_pos, koed_by_pos, reverse_targets_pos, reverse_koed_by_pos)` paired with the
     opponent's current-format `usage_rank` and exposure gaps (`usage_rank - list_pos`).
     NEVER invents win rates, percentages on rank-only opponent lists, or composite matchup scores.
  2. Pure factual relation tags:
     - `overrepresented_threat`: appears in `koed_by` despite lower usage (`usage_rank >= 15` and
       `usage_rank >= 2.5 * koed_by_pos`, or `usage_rank > 30`) — over-represented relative to
       raw ladder exposure.
     - `asymmetric_unfavorable`: in `koed_by` (not `ko_targets`), confirmed by reverse `ko_targets`
       or non-top-10 usage.
     - `asymmetric_favorable`: in `ko_targets` (not `koed_by`), confirmed by reverse `koed_by` or
       absence of reverse `ko_targets`.
     - `mutual_exchange`: present in both `ko_targets` and `koed_by` (`reciprocal_top5` when both
       positions are <= 5).
     - `high_exposure_baseline`: Top-5 usage species in `koed_by` without reverse `ko_targets`
       confirmation (primarily an exposure effect).
  3. Per-species & team-level `death_profile` from `koed_by_moves`: physical vs special split
     normalized across listed top-K lethal moves (with explicit `coverage_sum_pct` disclosure) and
     shared fatal moves hitting >= 2 team members. Never attributes `koed_by_moves` to a specific
     attacker species.
  4. KO-routed battery appendix candidates (outside global Top-K, excluded from Top-K counts/gates)
     and static CHECK <-> ladder KO divergence alerts.
"""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "observed_ko_relation.v1"
META_DATA_DIR = Path(__file__).resolve().parents[1] / "data"

BOUNDARY_NOTE = (
    "Ladder KO telemetry reflects real-battle knock-out frequency (rank-only on opponents, "
    "species-level / form-collapsed, influenced by doubles focus-fire and switching) — never "
    "a 1v1 win rate or composite strength score."
)
DEATH_PROFILE_NOTE = (
    "Aggregated from top-K `koed_by_moves` percentages (no attacker attribution; top-K shares do "
    "not sum to 100% — inspect coverage_sum_pct)."
)
DIVERGENCE_NOTE = (
    "Static 1v1 CHECK grades and ladder KO telemetry measure different surfaces (full-HP 1v1 vs "
    "live switching/partner/chip play). Divergences are disclosed as factual signals, not overrides."
)


def _norm_key(v: Any) -> str:
    return str(v or "").strip()


def _species_lookup_name(entry: dict[str, Any]) -> str:
    return str(entry.get("form_rep") or entry.get("name_en") or entry.get("name") or "").strip()


def _move_canonical_name(entry: dict[str, Any]) -> str:
    return str(entry.get("name_en") or entry.get("name") or "").strip()


def build_ko_index(
    ko_doc: dict[str, Any],
    usage_rank: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Pre-index a full `ko_<season>_<fmt>.json` document for O(1) bidirectional lookups."""
    rows = ko_doc.get("rows") or []
    usage = dict(usage_rank or {})
    # Backfill usage ranks from KO rows themselves when not supplied explicitly.
    for r in rows:
        en = str(r.get("pokemon_en") or "").strip()
        rk = r.get("rank")
        if en and isinstance(rk, int) and rk > 0 and en not in usage:
            usage[en] = rk

    by_dex: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_en: dict[str, dict[str, Any]] = {}
    by_slug: dict[str, dict[str, Any]] = {}
    targets_pos_by_dex: dict[str, dict[str, int]] = {}
    targets_src_by_dex: dict[str, dict[str, str]] = {}
    koed_by_pos_by_dex: dict[str, dict[str, int]] = {}
    koed_by_src_by_dex: dict[str, dict[str, str]] = {}

    for r in rows:
        en = str(r.get("pokemon_en") or "").strip()
        slug = str(r.get("slug") or "").strip()
        dex_key = _norm_key(r.get("pokedex_no"))
        if en:
            by_en[en.casefold()] = r
        if slug:
            by_slug[slug.casefold()] = r
        if dex_key:
            by_dex[dex_key].append(r)
            panels = r.get("panels") or {}
            t_map = targets_pos_by_dex.setdefault(dex_key, {})
            t_src = targets_src_by_dex.setdefault(dex_key, {})
            for e in panels.get("ko_targets") or []:
                ek = _norm_key(e.get("key"))
                pos = e.get("rank")
                if ek and isinstance(pos, int) and (ek not in t_map or pos < t_map[ek]):
                    t_map[ek] = pos
                    if en:
                        t_src[ek] = en
            k_map = koed_by_pos_by_dex.setdefault(dex_key, {})
            k_src = koed_by_src_by_dex.setdefault(dex_key, {})
            for e in panels.get("koed_by") or []:
                ek = _norm_key(e.get("key"))
                pos = e.get("rank")
                if ek and isinstance(pos, int) and (ek not in k_map or pos < k_map[ek]):
                    k_map[ek] = pos
                    if en:
                        k_src[ek] = en

    # Usage rank by dex number (minimum/best usage rank across forms of that dex number).
    usage_by_dex: dict[str, int] = {}
    en_by_dex: dict[str, str] = {}
    slug_by_dex: dict[str, str] = {}
    for dex_key, rlist in by_dex.items():
        best_r: int | None = None
        best_en = ""
        best_slug = ""
        for r in rlist:
            en = str(r.get("pokemon_en") or "").strip()
            sl = str(r.get("slug") or "").strip()
            rk = usage.get(en) if en in usage else r.get("rank")
            if isinstance(rk, int) and rk > 0 and (best_r is None or rk < best_r):
                best_r = rk
                best_en = en
                best_slug = sl
            elif not best_en and en:
                best_en = en
                best_slug = sl
        if best_r is not None:
            usage_by_dex[dex_key] = best_r
        if best_en:
            en_by_dex[dex_key] = best_en
        if best_slug:
            slug_by_dex[dex_key] = best_slug

    cov = ko_doc.get("coverage") or {}
    return {
        "season": ko_doc.get("season"),
        "rule": ko_doc.get("rule"),
        "format": ko_doc.get("format"),
        "updated_at": ko_doc.get("updated_at"),
        "move_share": cov.get("move_share", "absent"),
        "opponent_depth": cov.get("opponent_depth", 10),
        "usage_rank": usage,
        "usage_by_dex": usage_by_dex,
        "en_by_dex": en_by_dex,
        "slug_by_dex": slug_by_dex,
        "by_dex": dict(by_dex),
        "by_en": by_en,
        "by_slug": by_slug,
        "targets_pos_by_dex": targets_pos_by_dex,
        "targets_src_by_dex": targets_src_by_dex,
        "koed_by_pos_by_dex": koed_by_pos_by_dex,
        "koed_by_src_by_dex": koed_by_src_by_dex,
    }


def death_profile_for_row(
    row: dict[str, Any],
    *,
    move_share_mode: str = "ranked_pct",
) -> dict[str, Any]:
    """Summarize `koed_by_moves` into physical/special split, top types, and top fatal moves."""
    panels = row.get("panels") or {}
    moves = panels.get("koed_by_moves")
    if move_share_mode == "absent" or not isinstance(moves, list) or not moves:
        return {
            "available": False,
            "reason": "move_share_absent" if move_share_mode == "absent" else "no_koed_by_moves",
            "note": DEATH_PROFILE_NOTE,
        }

    phys_raw = 0.0
    spec_raw = 0.0
    other_raw = 0.0
    coverage_sum = 0.0
    by_type: dict[str, dict[str, Any]] = {}
    top_moves: list[dict[str, Any]] = []

    for e in moves:
        if not isinstance(e, dict):
            continue
        pct = e.get("percentage")
        if not isinstance(pct, (int, float)) or isinstance(pct, bool) or pct <= 0:
            continue
        pct_f = float(pct)
        coverage_sum += pct_f
        cat = str(e.get("category") or "").strip().lower()
        if cat == "physical":
            phys_raw += pct_f
        elif cat == "special":
            spec_raw += pct_f
        else:
            other_raw += pct_f

        mv_type = str(e.get("type") or "").strip().capitalize()
        if mv_type:
            tb = by_type.setdefault(mv_type, {"type": mv_type, "pct_sum": 0.0, "move_count": 0})
            tb["pct_sum"] += pct_f
            tb["move_count"] += 1

        top_moves.append({
            "name": _move_canonical_name(e),
            "name_zh": e.get("name"),
            "name_ja": e.get("name_ja"),
            "percentage": round(pct_f, 2),
            "type": mv_type or None,
            "category": cat.capitalize() if cat else None,
        })

    dmg_total = phys_raw + spec_raw
    phys_share = round(phys_raw / dmg_total, 4) if dmg_total > 0 else None
    spec_share = round(spec_raw / dmg_total, 4) if dmg_total > 0 else None
    top_types = sorted(
        (
            {"type": v["type"], "pct_sum": round(v["pct_sum"], 2), "move_count": v["move_count"]}
            for v in by_type.values()
        ),
        key=lambda x: (-x["pct_sum"], x["type"]),
    )[:4]
    top_moves.sort(key=lambda x: (-x["percentage"], x["name"]))

    return {
        "available": True,
        "physical_pct_raw": round(phys_raw, 2),
        "special_pct_raw": round(spec_raw, 2),
        "other_pct_raw": round(other_raw, 2),
        "coverage_sum_pct": round(coverage_sum, 2),
        "physical_share": phys_share,
        "special_share": spec_share,
        "top_types": top_types,
        "top_moves": top_moves[:5],
        "note": DEATH_PROFILE_NOTE,
    }


def analyze_species_ko(
    ko_doc: dict[str, Any],
    row: dict[str, Any],
    usage_rank: dict[str, int] | None = None,
    *,
    ko_index: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute bidirectional exposure-aware KO relations + lethal move profile for one row."""
    idx = ko_index if ko_index is not None else build_ko_index(ko_doc, usage_rank)
    usage = idx["usage_rank"]
    usage_by_dex = idx["usage_by_dex"]
    targets_by_dex = idx["targets_pos_by_dex"]
    targets_src_by_dex = idx.get("targets_src_by_dex") or {}
    koed_by_dex = idx["koed_by_pos_by_dex"]
    koed_by_src_by_dex = idx.get("koed_by_src_by_dex") or {}

    subj_dex = _norm_key(row.get("pokedex_no"))
    subj_en = str(row.get("pokemon_en") or "").strip()
    panels = row.get("panels") or {}

    # Aggregate best (lowest) list position per opponent dex key while tracking form collapse.
    opp_info: dict[str, dict[str, Any]] = {}

    def _register(entry: dict[str, Any], side: str) -> None:
        ek = _norm_key(entry.get("key"))
        pos = entry.get("rank")
        if not ek or not isinstance(pos, int):
            return
        is_collapsed = bool(entry.get("form_collapsed")) or len(idx["by_dex"].get(ek) or []) > 1
        has_explicit_form = bool(entry.get("form_rep"))
        raw_sp = _species_lookup_name(entry)
        # When upstream collapses forms under one national dex number without an explicit form_rep,
        # prefer the highest-usage representative form for that dex key (e.g. Ninetales-Alola #20,
        # Rotom-Wash #31, Goodra-Hisui #39) instead of mis-assigning the base form's low usage rank.
        if is_collapsed and not has_explicit_form and ek in idx["en_by_dex"]:
            sp_en = idx["en_by_dex"][ek]
            opp_usage = usage_by_dex.get(ek) or usage.get(sp_en) or usage.get(str(entry.get("name_en") or ""))
        else:
            sp_en = raw_sp or idx["en_by_dex"].get(ek) or ek
            opp_usage = usage.get(sp_en) or usage.get(str(entry.get("name_en") or "")) or usage_by_dex.get(ek)
        rec = opp_info.get(ek)
        if rec is None:
            rep_row = idx["by_en"].get(sp_en.casefold())
            rep_slug = (
                (rep_row.get("slug") if isinstance(rep_row, dict) else None)
                or idx["slug_by_dex"].get(ek)
            )
            rec = {
                "national_dex": int(ek) if ek.isdigit() else None,
                "dex_key": ek,
                "species": sp_en,
                "slug": rep_slug,
                "name_en": sp_en if (is_collapsed and not has_explicit_form and ek in idx["en_by_dex"]) else str(entry.get("name_en") or sp_en),
                "name_zh": entry.get("name"),
                "name_ja": entry.get("name_ja"),
                "form_rep": entry.get("form_rep"),
                "usage_rank": opp_usage,
                "ko_targets_pos": None,
                "koed_by_pos": None,
                "form_collapsed": is_collapsed,
            }
            opp_info[ek] = rec
        else:
            if rec.get(side) is not None:
                rec["form_collapsed"] = True
        if rec[side] is None or pos < rec[side]:
            rec[side] = pos

    for e in panels.get("ko_targets") or []:
        _register(e, "ko_targets_pos")
    for e in panels.get("koed_by") or []:
        _register(e, "koed_by_pos")

    relations: list[dict[str, Any]] = []
    overrepresented: list[dict[str, Any]] = []
    asym_fav: list[dict[str, Any]] = []
    asym_unfav: list[dict[str, Any]] = []
    mutual: list[dict[str, Any]] = []
    high_exp: list[dict[str, Any]] = []

    for ek, rec in opp_info.items():
        t_pos = rec["ko_targets_pos"]
        k_pos = rec["koed_by_pos"]
        rev_t = (targets_by_dex.get(ek) or {}).get(subj_dex) if subj_dex else None
        rev_k = (koed_by_dex.get(ek) or {}).get(subj_dex) if subj_dex else None
        rev_t_src = (targets_src_by_dex.get(ek) or {}).get(subj_dex) if rev_t is not None else None
        rev_k_src = (koed_by_src_by_dex.get(ek) or {}).get(subj_dex) if rev_k is not None else None
        rev_src_form = None
        if rev_t_src and rev_t_src != rec["species"]:
            rev_src_form = rev_t_src
        elif rev_k_src and rev_k_src != rec["species"]:
            rev_src_form = rev_k_src
        u_rk = rec["usage_rank"]
        gap_out = (u_rk - t_pos) if (isinstance(u_rk, int) and isinstance(t_pos, int)) else None
        gap_in = (u_rk - k_pos) if (isinstance(u_rk, int) and isinstance(k_pos, int)) else None

        tags: list[str] = []
        is_mirror = bool(subj_dex and ek == subj_dex)
        is_overrep = False
        if is_mirror:
            tags.append("mirror")
        else:
            is_overrep = (
                isinstance(k_pos, int)
                and isinstance(u_rk, int)
                and ((u_rk >= 15 and u_rk >= 2.5 * k_pos) or (u_rk > 30 and k_pos <= 10))
            )
            if is_overrep:
                tags.append("overrepresented_threat")

            if isinstance(t_pos, int) and isinstance(k_pos, int):
                tags.append("mutual_exchange")
            elif isinstance(k_pos, int) and t_pos is None:
                if isinstance(u_rk, int) and u_rk <= 5 and rev_t is None:
                    tags.append("high_exposure_baseline")
                elif rev_t is not None or (isinstance(u_rk, int) and u_rk > 10):
                    tags.append("asymmetric_unfavorable")
                else:
                    tags.append("koed_by_only")
            elif isinstance(t_pos, int) and k_pos is None:
                if rev_k is not None or rev_t is None:
                    tags.append("asymmetric_favorable")
                else:
                    tags.append("ko_targets_only")

        reciprocal_top5 = bool(
            not is_mirror
            and isinstance(t_pos, int) and t_pos <= 5
            and isinstance(k_pos, int) and k_pos <= 5
        )
        item = {
            "species": rec["species"],
            "slug": rec.get("slug"),
            "name_en": rec["name_en"],
            "name_zh": rec["name_zh"],
            "name_ja": rec["name_ja"],
            "national_dex": rec["national_dex"],
            "usage_rank": u_rk,
            "ko_targets_pos": t_pos,
            "koed_by_pos": k_pos,
            "reverse_targets_pos": rev_t,
            "reverse_koed_by_pos": rev_k,
            **({"reverse_source_form": rev_src_form} if rev_src_form else {}),
            "exposure_gap_out": gap_out,
            "exposure_gap_in": gap_in,
            "reciprocal_top5": reciprocal_top5,
            "form_collapsed": rec["form_collapsed"],
            "relation_tags": tags,
        }
        relations.append(item)
        if is_overrep:
            overrepresented.append(item)
        if "asymmetric_favorable" in tags:
            asym_fav.append(item)
        if "asymmetric_unfavorable" in tags:
            asym_unfav.append(item)
        if "mutual_exchange" in tags:
            mutual.append(item)
        if "high_exposure_baseline" in tags:
            high_exp.append(item)

    # Deterministic, facts-based ordering (position / exposure gap, alphabetical tie-break).
    overrepresented.sort(key=lambda x: (-(x["exposure_gap_in"] or 0), x["koed_by_pos"] or 99, x["species"]))
    asym_unfav.sort(key=lambda x: (x["koed_by_pos"] or 99, x["reverse_targets_pos"] or 99, x["species"]))
    asym_fav.sort(key=lambda x: (x["ko_targets_pos"] or 99, x["reverse_koed_by_pos"] or 99, x["species"]))
    mutual.sort(key=lambda x: (not x["reciprocal_top5"], min(x["ko_targets_pos"] or 99, x["koed_by_pos"] or 99), x["species"]))
    high_exp.sort(key=lambda x: (x["usage_rank"] or 999, x["koed_by_pos"] or 99, x["species"]))
    relations.sort(key=lambda x: (min(x["koed_by_pos"] or 99, x["ko_targets_pos"] or 99), x["species"]))

    return {
        "schema_version": SCHEMA_VERSION,
        "species": subj_en,
        "format": idx["format"],
        "season": idx["season"],
        "rule": idx["rule"],
        "opponent_depth": idx["opponent_depth"],
        "overrepresented_threats": overrepresented,
        "asymmetric_unfavorable": asym_unfav,
        "asymmetric_favorable": asym_fav,
        "mutual_exchanges": mutual,
        "high_exposure_baseline": high_exp,
        "relations": relations,
        "death_profile": death_profile_for_row(row, move_share_mode=idx["move_share"]),
        "boundary_note": BOUNDARY_NOTE,
    }


def _find_row_for_species(idx: dict[str, Any], species: str) -> dict[str, Any] | None:
    """Resolve a team member name (including Mega form -> base species) to its KO row."""
    sp = species.strip()
    if not sp:
        return None
    hit = idx["by_en"].get(sp.casefold())
    if hit is not None:
        return hit
    # Mega forms in KO telemetry are grouped under base species' national dex number.
    if sp.startswith("Mega "):
        base = sp[5:]
        for suf in (" X", " Y", " Z"):
            if base.endswith(suf):
                base = base[:-len(suf)]
        hit = idx["by_en"].get(base.casefold())
        if hit is not None:
            return hit
    return None


def ko_routed_candidates(
    team_species: list[str],
    ko_doc: dict[str, Any],
    usage_rank: dict[str, int] | None,
    exclude_species: set[str],
    *,
    max_extra: int = 6,
    ko_index: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Discover up to `max_extra` high-signal KO threats outside the global Top-K battery.

    Candidates are strictly tagged `row_source="ko_routed"` with concrete `ko_route_reason`
    witnesses so downstream `matchup.py` keeps them segregated from global Top-K counts and gates.
    """
    if max_extra <= 0 or not team_species:
        return []
    idx = ko_index if ko_index is not None else build_ko_index(ko_doc, usage_rank)
    excluded_cf = {s.casefold() for s in exclude_species if s}
    excluded_dex: set[str] = set()
    for sp in exclude_species:
        ex_row = _find_row_for_species(idx, sp)
        if ex_row is not None and ex_row.get("pokedex_no") is not None:
            excluded_dex.add(_norm_key(ex_row.get("pokedex_no")))

    cands: dict[str, dict[str, Any]] = {}
    for member in team_species:
        row = _find_row_for_species(idx, member)
        if row is None:
            continue
        analysis = analyze_species_ko(ko_doc, row, ko_index=idx)
        for rel in analysis["overrepresented_threats"]:
            opp = rel["species"]
            rel_dex = _norm_key(rel.get("national_dex"))
            if not opp or opp.casefold() in excluded_cf:
                continue
            if rel.get("form_collapsed") and rel_dex and rel_dex in excluded_dex:
                continue
            bucket = cands.setdefault(opp, {
                "pokemon_en": opp,
                "usage_rank": rel["usage_rank"],
                "row_source": "ko_routed",
                "ko_route_reason": {
                    "signal": "overrepresented_threat",
                    "triggered_by": [],
                    "min_koed_by_pos": rel["koed_by_pos"],
                    "usage_rank": rel["usage_rank"],
                    "max_exposure_gap": rel["exposure_gap_in"],
                    "form_collapsed": rel["form_collapsed"],
                },
            })
            rr = bucket["ko_route_reason"]
            if member not in rr["triggered_by"]:
                rr["triggered_by"].append(member)
            if isinstance(rel["koed_by_pos"], int) and (
                rr["min_koed_by_pos"] is None or rel["koed_by_pos"] < rr["min_koed_by_pos"]
            ):
                rr["min_koed_by_pos"] = rel["koed_by_pos"]
            if isinstance(rel["exposure_gap_in"], int) and (
                rr["max_exposure_gap"] is None or rel["exposure_gap_in"] > rr["max_exposure_gap"]
            ):
                rr["max_exposure_gap"] = rel["exposure_gap_in"]

    ordered = sorted(
        cands.values(),
        key=lambda r: (
            -len(r["ko_route_reason"]["triggered_by"]),
            r["ko_route_reason"]["min_koed_by_pos"] or 99,
            -(r["ko_route_reason"]["max_exposure_gap"] or 0),
            r["pokemon_en"],
        ),
    )
    return ordered[:max_extra]


def ko_check_divergences(
    check_coverage: dict[str, Any] | None,
    team_species: list[str],
    ko_doc: dict[str, Any],
    usage_rank: dict[str, int] | None = None,
    *,
    ko_index: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Flag opponents with static C2 floor that still show ladder KO pressure against team members."""
    if not isinstance(check_coverage, dict) or not team_species:
        return []
    idx = ko_index if ko_index is not None else build_ko_index(ko_doc, usage_rank)

    # Precompute adverse ladder KO signals per opponent across team members.
    adverse_by_opp: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for member in team_species:
        row = _find_row_for_species(idx, member)
        if row is None:
            continue
        analysis = analyze_species_ko(ko_doc, row, ko_index=idx)
        for rel in analysis["relations"]:
            tags = set(rel.get("relation_tags") or [])
            if not (tags & {"overrepresented_threat", "asymmetric_unfavorable"}):
                continue
            opp_cf = str(rel["species"]).casefold()
            adverse_by_opp[opp_cf].append({
                "member": member,
                "koed_by_pos": rel["koed_by_pos"],
                "reverse_targets_pos": rel["reverse_targets_pos"],
                "exposure_gap_in": rel["exposure_gap_in"],
                "relation_tags": rel["relation_tags"],
            })

    out: list[dict[str, Any]] = []
    for entry in check_coverage.get("by_opponent") or []:
        if not isinstance(entry, dict):
            continue
        opp = str(entry.get("opponent") or "").strip()
        floor = (entry.get("observed_floor") or {}).get("grade")
        if not opp or floor != "C2":
            continue
        hits = adverse_by_opp.get(opp.casefold())
        if not hits and opp.startswith("Mega "):
            base = opp[5:]
            for suf in (" X", " Y", " Z"):
                if base.endswith(suf):
                    base = base[:-len(suf)]
            hits = adverse_by_opp.get(base.casefold())
        if not hits:
            continue
        out.append({
            "opponent": opp,
            "usage_rank": entry.get("usage_rank"),
            "static_floor": floor,
            "affected_members": sorted(hits, key=lambda h: (h["koed_by_pos"] or 99, h["member"])),
            "note": DIVERGENCE_NOTE,
        })
    out.sort(key=lambda d: (-len(d["affected_members"]), d["usage_rank"] or 999, d["opponent"]))
    return out


def team_death_profile(
    team_species: list[str],
    ko_doc: dict[str, Any],
    *,
    ko_index: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Aggregate `koed_by_moves` across a team to expose shared physical/special lethal profiles."""
    if not team_species:
        return None
    idx = ko_index if ko_index is not None else build_ko_index(ko_doc)
    if idx["move_share"] == "absent":
        return {
            "schema_version": SCHEMA_VERSION,
            "available": False,
            "reason": "move_share_absent",
            "format": idx["format"],
            "season": idx["season"],
            "members_with_data": 0,
            "members_total": len(team_species),
            "note": DEATH_PROFILE_NOTE,
        }

    per_member: list[dict[str, Any]] = []
    move_hits: dict[str, dict[str, Any]] = {}
    type_hits: dict[str, dict[str, Any]] = {}
    phys_shares: list[float] = []
    spec_shares: list[float] = []

    for sp in team_species:
        row = _find_row_for_species(idx, sp)
        if row is None:
            continue
        dp = death_profile_for_row(row, move_share_mode=idx["move_share"])
        if not dp.get("available"):
            continue
        if isinstance(dp.get("physical_share"), (int, float)):
            phys_shares.append(float(dp["physical_share"]))
        if isinstance(dp.get("special_share"), (int, float)):
            spec_shares.append(float(dp["special_share"]))
        per_member.append({
            "species": sp,
            "physical_share": dp["physical_share"],
            "special_share": dp["special_share"],
            "coverage_sum_pct": dp["coverage_sum_pct"],
            "top_moves": dp["top_moves"][:3],
        })
        panels = row.get("panels") or {}
        seen_types_for_member: dict[str, float] = defaultdict(float)
        for e in panels.get("koed_by_moves") or []:
            pct = e.get("percentage")
            if not isinstance(pct, (int, float)) or isinstance(pct, bool) or pct <= 0:
                continue
            mv = _move_canonical_name(e)
            mv_type = str(e.get("type") or "").strip().capitalize() or None
            mv_cat = str(e.get("category") or "").strip().capitalize() or None
            if mv:
                mh = move_hits.setdefault(mv, {
                    "move": mv,
                    "name_zh": e.get("name"),
                    "name_ja": e.get("name_ja"),
                    "type": mv_type,
                    "category": mv_cat,
                    "exposed_members": [],
                })
                if not any(m["species"] == sp for m in mh["exposed_members"]):
                    mh["exposed_members"].append({"species": sp, "percentage": round(float(pct), 2)})
            if mv_type:
                seen_types_for_member[mv_type] += float(pct)
        for tp, tp_sum in seen_types_for_member.items():
            th = type_hits.setdefault(tp, {"type": tp, "exposed_members": []})
            th["exposed_members"].append({"species": sp, "pct_sum": round(tp_sum, 2)})

    if not per_member:
        return {
            "schema_version": SCHEMA_VERSION,
            "available": False,
            "reason": "no_team_members_in_ko_store",
            "format": idx["format"],
            "season": idx["season"],
            "members_with_data": 0,
            "members_total": len(team_species),
            "note": DEATH_PROFILE_NOTE,
        }

    shared_moves = []
    for mh in move_hits.values():
        mems = mh["exposed_members"]
        if len(mems) >= 2:
            avg_p = round(sum(m["percentage"] for m in mems) / len(mems), 2)
            shared_moves.append({
                "move": mh["move"],
                "name_zh": mh["name_zh"],
                "name_ja": mh["name_ja"],
                "type": mh["type"],
                "category": mh["category"],
                "member_count": len(mems),
                "avg_pct": avg_p,
                "exposed_members": sorted(mems, key=lambda x: (-x["percentage"], x["species"])),
            })
    shared_moves.sort(key=lambda x: (-x["member_count"], -x["avg_pct"], x["move"]))

    shared_types = []
    for th in type_hits.values():
        mems = th["exposed_members"]
        avg_p = round(sum(m["pct_sum"] for m in mems) / len(per_member), 2)
        shared_types.append({
            "type": th["type"],
            "member_count": len(mems),
            "team_avg_pct": avg_p,
        })
    shared_types.sort(key=lambda x: (-x["team_avg_pct"], -x["member_count"], x["type"]))

    return {
        "schema_version": SCHEMA_VERSION,
        "available": True,
        "format": idx["format"],
        "season": idx["season"],
        "rule": idx["rule"],
        "members_with_data": len(per_member),
        "members_total": len(team_species),
        "physical_share": round(sum(phys_shares) / len(phys_shares), 4) if phys_shares else None,
        "special_share": round(sum(spec_shares) / len(spec_shares), 4) if spec_shares else None,
        "shared_fatal_moves": shared_moves[:8],
        "shared_fatal_types": shared_types[:6],
        "per_member": per_member,
        "note": DEATH_PROFILE_NOTE,
    }


def load_current_ko_and_ranks(
    fmt: str,
    *,
    season: str | None = None,
    data_dir: Path | None = None,
) -> tuple[dict[str, Any] | None, dict[str, int]]:
    """Read current-season KO store and usage ranks directly from disk (no subprocess)."""
    base = data_dir or META_DATA_DIR
    if not season:
        cur_path = base / "current.json"
        if not cur_path.is_file():
            return None, {}
        season = json.loads(cur_path.read_text(encoding="utf-8")).get("current", {}).get("season")
    if not season:
        return None, {}
    ko_path = base / f"ko_{season}_{fmt}.json"
    if not ko_path.is_file():
        return None, {}
    ko_doc = json.loads(ko_path.read_text(encoding="utf-8"))
    ranks: dict[str, int] = {}
    rk_path = base / f"ranking_{season}_{fmt}.json"
    if rk_path.is_file():
        rk_doc = json.loads(rk_path.read_text(encoding="utf-8"))
        for r in rk_doc.get("rows") or []:
            en = r.get("pokemon_en") or r.get("name")
            if en and isinstance(r.get("rank"), int):
                ranks[str(en)] = int(r["rank"])
    return ko_doc, ranks
