#!/usr/bin/env python
"""Selection matrix (M2 core) — OBJECTIVE FACTS ONLY.

Champions is bring-6 / pick-3 (singles) or pick-4 (doubles), and only ONE member may Mega Evolve
per battle. This operator enumerates the legal pick subsets and reports objective facts for each —
who's in it, which member(s) could Mega (and into what), the base-Speed ordering, and the types
present — so the AI can reason about the 6vN choice. It assigns NO strength score and names NO single
best pick; it does not rank combos, only lists them in a stable, neutral order.

Optional CHECK coverage comes from the supplied matchup battery, including its opponent scope and
field conditions. Lead/back constraints, partner synergy and full turn sequences remain outside it.

External lookups are injected (dex_fn / item_fn) so the logic is unit-testable offline.
"""
from __future__ import annotations

from itertools import combinations
from typing import Any, Callable

import checks
import selection_duty
import team_i18n as i18n
from mega import mega_form_from_maps

PICK_SIZE = {"single": 3, "double": 4}
MAX_ACTIVE_MEGAS = 1


_GRADE_RANK = {"C0": 0, "C1": 1, "C2": 2}
_FILTER_KEYS = frozenset({"require_no_c0", "must_cover", "require_member", "active_mega"})


def _row_slot_key(row: dict[str, Any], fallback_idx: int) -> int:
    idx = row.get("source_index")
    if isinstance(idx, int) and not isinstance(idx, bool):
        return idx
    return fallback_idx


def _combo_check_coverage(
    members: list[str],
    grid: list[dict[str, Any]],
    slot_indices: tuple[int, ...] | None = None,
) -> dict[str, Any] | None:
    """Per-lineup CHECK coverage, as OBJECTIVE per-opponent facts — NEVER a lineup score/ranking."""
    if slot_indices is not None and any(isinstance(r.get("source_index"), int) for r in grid):
        wanted_slots = set(slot_indices)
        rows = [r for idx, r in enumerate(grid) if _row_slot_key(r, idx) in wanted_slots]
    else:
        wanted = set(members)
        rows = [r for r in grid if r.get("member") in wanted]
    if not rows:
        return None
    cov = checks.coverage_summary(rows)
    return {
        "grade_distribution": cov.get("grade_distribution"),   # a COUNT for THIS lineup, never a score
        "by_opponent": cov.get("by_opponent"),                 # explicit witnessed observed floors
        "holes": cov.get("holes"),                             # opponents with no safe switch-in check
        "note": "per-lineup coverage FACTS (strongest member per retained variant, then witnessed "
                "observed floor per opponent); "
                "a per-opponent label table + counts, NEVER a lineup score and lineups are NOT ranked "
                "by it — the hole list is the actionable fact, the pick stays your judgment (design §1).",
    }


def _normalize_filters(filters: dict[str, Any] | None) -> dict[str, Any] | None:
    if filters is None:
        return None
    if not isinstance(filters, dict):
        raise ValueError("filters must be a JSON object")
    unknown = sorted(set(filters) - _FILTER_KEYS)
    if unknown:
        raise ValueError(f"unsupported selection filter(s): {', '.join(unknown)}")
    out: dict[str, Any] = {}
    if "require_no_c0" in filters and filters["require_no_c0"] is not None:
        if type(filters["require_no_c0"]) is not bool:
            raise ValueError("filters.require_no_c0 must be a boolean")
        out["require_no_c0"] = filters["require_no_c0"]
    else:
        out["require_no_c0"] = False

    def _str_list(val: Any, key: str) -> list[str]:
        if val is None:
            return []
        if isinstance(val, str):
            val = [val]
        if not isinstance(val, list) or any(not isinstance(x, str) or not x.strip() for x in val):
            raise ValueError(f"filters.{key} must be a list of non-empty strings")
        return list(dict.fromkeys(x.strip() for x in val))

    out["must_cover"] = _str_list(filters.get("must_cover"), "must_cover")

    raw_req = filters.get("require_member")
    if raw_req is None:
        out["require_member"] = []
    else:
        if isinstance(raw_req, (str, int)) and not isinstance(raw_req, bool):
            raw_req = [raw_req]
        if not isinstance(raw_req, list) or any(
            isinstance(x, bool) or not (isinstance(x, int) or (isinstance(x, str) and x.strip()))
            for x in raw_req
        ):
            raise ValueError("filters.require_member must be a list of slot indices or species names")
        req_clean: list[int | str] = []
        for x in raw_req:
            val: int | str = x if isinstance(x, int) else x.strip()
            if val not in req_clean:
                req_clean.append(val)
        out["require_member"] = req_clean

    raw_mega = filters.get("active_mega")
    if raw_mega is None:
        out["active_mega"] = None
    elif isinstance(raw_mega, str) and raw_mega.strip():
        out["active_mega"] = raw_mega.strip()
    else:
        raise ValueError("filters.active_mega must be a species/Mega-form name or 'none'")
    return out


def _mega_verification(
    mega_options: list[dict[str, Any]],
    active_mega: str | None,
) -> tuple[bool, list[str], str | None]:
    """Assess whether `check_grid` verifies this combo's battle forms under one-active-Mega rules.

    `matchup.py` evaluates every Mega-stone holder in its Mega run form, never its base form.
    Therefore any combo with >1 stone holder, or any combo with >=1 stone holder when
    `active_mega == 'none'`, has at least one un-Mega'd stone holder lacking base-form results.
    """
    if not mega_options:
        return True, [], None
    if active_mega is not None and active_mega.casefold() == "none":
        reasons = [f"unverified_non_active_mega:{o['member']}" for o in mega_options]
        return False, reasons, None
    if active_mega is not None:
        matched = next(
            (o for o in mega_options if active_mega in (o["member"], o["form"])),
            None,
        )
        if matched is None:
            return False, [], None
        others = [o for o in mega_options if o is not matched]
        if others:
            reasons = [f"unverified_non_active_mega:{o['member']}" for o in others]
            return False, reasons, matched["form"]
        return True, [], matched["form"]
    if len(mega_options) > MAX_ACTIVE_MEGAS:
        reasons = [f"unverified_non_active_mega:{o['member']}" for o in mega_options]
        return False, reasons, None
    return True, [], mega_options[0]["form"]


def _evaluate_combo_filters(
    combo: dict[str, Any],
    filters: dict[str, Any],
    *,
    has_grid: bool,
    pick_size: int | None = None,
    legality_status: str | None = None,
) -> dict[str, Any]:
    """Evaluate declarative filters on one combo, returning pass/fail + concrete exclusion witnesses."""
    witnesses: list[dict[str, Any]] = []
    mega_options = combo.get("mega_options") or []
    active_mega = filters.get("active_mega")

    # 0) Structural legality guard: undersized, duplicate-species, or invalid rosters never pass selection filters.
    members = list(combo.get("members") or [])
    if pick_size is not None and len(members) < pick_size:
        witnesses.append({"kind": "undersized_roster", "pick_size": pick_size, "actual": len(members)})
    elif combo.get("legal_pick_complete") is False:
        if len(set(members)) < len(members):
            witnesses.append({"kind": "duplicate_species"})
        elif legality_status == "invalid":
            witnesses.append({"kind": "illegal_team"})
        else:
            witnesses.append({"kind": "undersized_roster", "actual": len(members)})
    if len(set(members)) < len(members) and not any(w["kind"] == "duplicate_species" for w in witnesses):
        witnesses.append({"kind": "duplicate_species"})
    if legality_status == "invalid" and not any(w["kind"] == "illegal_team" for w in witnesses):
        witnesses.append({"kind": "illegal_team"})

    # 1) Structural: require_member (matches slot index, registered species, or Mega form)
    combo_slots = set(combo.get("member_slots") or [])
    combo_names = set(combo.get("members") or []) | {o["form"] for o in mega_options}
    for req in filters.get("require_member") or []:
        if isinstance(req, int):
            if req not in combo_slots:
                witnesses.append({"kind": "missing_member", "member": req})
        else:
            if req not in combo_names:
                witnesses.append({"kind": "missing_member", "member": req})

    # 2) Structural: active_mega
    selected_active: str | None = None
    if active_mega is not None and active_mega.casefold() != "none":
        matched = next((o for o in mega_options if active_mega in (o["member"], o["form"])), None)
        if matched is None:
            witnesses.append({"kind": "missing_active_mega", "expected": active_mega})
        else:
            selected_active = matched["form"]

    calc_verified, unverified_reasons, derived_active = _mega_verification(mega_options, active_mega)
    if selected_active is None:
        selected_active = derived_active

    # 3) Coverage predicates (require verified complete check_coverage; never pass on missing evidence)
    need_no_c0 = bool(filters.get("require_no_c0"))
    must_cover = list(filters.get("must_cover") or [])
    if need_no_c0 or must_cover:
        cc = combo.get("check_coverage")
        by_opp_list = (cc.get("by_opponent") or []) if isinstance(cc, dict) else []
        by_opp = {r["opponent"]: r for r in by_opp_list if isinstance(r, dict) and r.get("opponent")}
        if not has_grid or not isinstance(cc, dict) or not by_opp:
            witnesses.append({"kind": "missing_check_evidence"})
        else:
            if not calc_verified:
                witnesses.append({"kind": "unverified_mega_branch", "reasons": list(unverified_reasons)})
            if need_no_c0:
                incomplete = [r["opponent"] for r in by_opp_list if not r.get("calculation_complete")]
                c0_opps = [
                    r["opponent"] for r in by_opp_list
                    if r.get("calculation_complete")
                    and (r.get("observed_floor") or {}).get("grade") == "C0"
                ]
                if incomplete:
                    witnesses.append({"kind": "incomplete_calculation", "opponents": incomplete})
                if c0_opps:
                    witnesses.append({"kind": "c0_opponents", "opponents": c0_opps})
            for opp in must_cover:
                row = by_opp.get(opp)
                if row is None:
                    witnesses.append({"kind": "opponent_not_in_battery", "opponents": [opp]})
                elif not row.get("calculation_complete"):
                    witnesses.append({"kind": "incomplete_calculation", "opponents": [opp]})
                else:
                    floor = (row.get("observed_floor") or {}).get("grade")
                    if floor not in ("C1", "C2"):
                        witnesses.append({
                            "kind": "uncovered_opponent",
                            "opponents": [opp],
                            "observed_floor": floor,
                            "witness_variant_ids": list((row.get("observed_floor") or {}).get("witness_variant_ids") or []),
                        })

    return {
        "passed": len(witnesses) == 0,
        "exclusion_witnesses": witnesses,
        "selected_active_mega": selected_active,
        "calculation_verified": calc_verified,
        "unverified_reasons": unverified_reasons,
    }


def _build_preview_matrix(
    combos: list[dict[str, Any]],
    check_grid: list[dict[str, Any]],
    pick: int,
    *,
    active_mega: str | None = None,
) -> dict[str, Any] | None:
    """Neutral bidirectional preview matrix over explicit 1..6 stated opponents (ZERO extra NCP)."""
    opp_order: list[str] = []
    seen_opps: set[str] = set()
    for row in check_grid:
        for cell in row.get("cells") or []:
            opp = cell.get("opponent")
            if opp and opp not in seen_opps:
                seen_opps.add(opp)
                opp_order.append(opp)
    if not opp_order:
        return None

    sorted_opps = sorted(opp_order)
    if len(sorted_opps) >= pick:
        opponent_mode = "pick_subsets"
        opp_legal_complete = True
        opp_groups = [list(g) for g in combinations(sorted_opps, pick)]
    else:
        opponent_mode = "per_opponent"
        opp_legal_complete = False
        opp_groups = [[o] for o in sorted_opps]

    # Pre-index rows by slot key
    has_slot_idx = any(isinstance(r.get("source_index"), int) for r in check_grid)
    grid_by_slot: dict[int, dict[str, Any]] = {}
    grid_by_species: dict[str, dict[str, Any]] = {}
    for idx, r in enumerate(check_grid):
        grid_by_slot[_row_slot_key(r, idx)] = r
        if r.get("member"):
            grid_by_species[r["member"]] = r

    matrix_rows: list[dict[str, Any]] = []
    for combo in combos:
        calc_verified, unverified_reasons, _ = _mega_verification(
            combo.get("mega_options") or [], active_mega
        )
        if has_slot_idx and combo.get("member_slots"):
            combo_rows = [grid_by_slot[s] for s in combo["member_slots"] if s in grid_by_slot]
        else:
            combo_rows = [grid_by_species[m] for m in combo["members"] if m in grid_by_species]
        cells_out: list[dict[str, Any]] = []
        for g_idx, opp_group in enumerate(opp_groups):
            group_set = set(opp_group)
            restricted_rows = [
                {**r, "cells": [c for c in (r.get("cells") or []) if c.get("opponent") in group_set]}
                for r in combo_rows
            ]
            cov = checks.coverage_summary(restricted_rows)
            by_opp = cov.get("by_opponent") or []
            by_opp_map = {r["opponent"]: r for r in by_opp if r.get("opponent")}
            calc_complete = (
                len(by_opp_map) == len(opp_group)
                and all(by_opp_map[o].get("calculation_complete") for o in opp_group)
            )
            floors = [
                (by_opp_map[o].get("observed_floor") or {}).get("grade")
                for o in opp_group if o in by_opp_map
            ]
            valid_floors = [g for g in floors if g in _GRADE_RANK]
            our_floor = (
                min(valid_floors, key=lambda g: _GRADE_RANK[g])
                if calc_complete and len(valid_floors) == len(opp_group)
                else None
            )
            witnesses: list[str] = []
            for o in opp_group:
                row_o = by_opp_map.get(o)
                if not row_o:
                    continue
                if our_floor is None or (row_o.get("observed_floor") or {}).get("grade") == our_floor:
                    for vid in (row_o.get("observed_floor") or {}).get("witness_variant_ids") or []:
                        if vid not in witnesses:
                            witnesses.append(vid)
            c0_opps = [
                o for o in opp_group
                if o in by_opp_map and (by_opp_map[o].get("observed_floor") or {}).get("grade") == "C0"
            ]

            # Reverse direction (can the opponent group answer our lineup members?)
            rev_dist = {"C2": 0, "C1": 0, "C0": 0, "unknown": 0}
            rev_c2_threats: list[dict[str, Any]] = []
            rev_unknown_members: list[str] = []
            rev_complete = True
            for r in restricted_rows:
                member_name = str(r.get("member") or "")
                cells_in_group = r.get("cells") or []
                opps_seen_for_member = {c.get("opponent") for c in cells_in_group if c.get("opponent")}
                missing_rev = (opps_seen_for_member != group_set) or any(
                    not isinstance(c.get("reverse_check"), dict)
                    or (c.get("reverse_check") or {}).get("grade") not in _GRADE_RANK
                    for c in cells_in_group
                )
                if missing_rev:
                    rev_complete = False
                    rev_unknown_members.append(member_name)
                valid_revs = [
                    (c, (c["reverse_check"]["grade"]))
                    for c in cells_in_group
                    if isinstance(c.get("reverse_check"), dict)
                    and (c["reverse_check"].get("grade") in _GRADE_RANK)
                ]
                if not valid_revs:
                    rev_dist["unknown"] += 1
                    continue
                top_rev = max((g for _, g in valid_revs), key=lambda g: _GRADE_RANK[g])
                if missing_rev and top_rev != "C2":
                    # Partial reverse data cannot safely claim C0/C1; keep unknown when C2 wasn't already witnessed.
                    rev_dist["unknown"] += 1
                else:
                    rev_dist[top_rev] += 1
                if top_rev == "C2":
                    by_entries = [
                        {"opponent": c.get("opponent"), "variant_id": c.get("opponent_variant") or c.get("opponent")}
                        for c, g in valid_revs if g == "C2"
                    ]
                    rev_c2_threats.append({"member": member_name, "by": by_entries})

            cells_out.append({
                "opponent_group_index": g_idx,
                "opponents": opp_group,
                "our_grade_distribution": cov.get("grade_distribution"),
                "our_observed_floor": our_floor,
                "our_c0_opponents": c0_opps,
                "witness_variant_ids": witnesses,
                "calculation_complete": calc_complete,
                "calculation_verified": calc_verified,
                **({"unverified_reasons": list(unverified_reasons)} if unverified_reasons else {}),
                "reverse_grade_distribution": rev_dist,
                "reverse_c2_threats": rev_c2_threats,
                "reverse_complete": rev_complete,
                "reverse_verified": bool(rev_complete and calc_verified),
                "reverse_unknown_members": rev_unknown_members,
            })
        matrix_rows.append({
            "lineup_index": combo["lineup_index"],
            "lineup_id": combo["lineup_id"],
            "member_slots": list(combo.get("member_slots") or []),
            "members": combo["members"],
            "legal_pick_complete": bool(combo.get("legal_pick_complete", True)),
            "calculation_verified": calc_verified,
            **({"unverified_reasons": list(unverified_reasons)} if unverified_reasons else {}),
            "cells": cells_out,
        })

    return {
        "opponent_mode": opponent_mode,
        "opponent_legal_pick_complete": opp_legal_complete,
        "opponents": sorted_opps,
        "opponent_groups": [
            {"opponent_group_index": i, "opponents": g} for i, g in enumerate(opp_groups)
        ],
        "rows": matrix_rows,
        "note": (
            "Neutral bidirectional preview facts over the stated opponent roster (ZERO extra NCP). "
            "Combos and opponent groups stay in neutral alphabetical order; no lead order or lineup "
            "ranking is emitted."
            + ("" if opp_legal_complete else
               f" Opponent roster has {len(sorted_opps)} < pick_size {pick}: shown per opponent, "
               "not as complete legal opponent picks.")
        ),
    }


def _mega_form_for(member: dict[str, Any], own_fact: dict[str, Any],
                   item_info: dict[str, dict], form_facts: dict[str, dict]) -> str | None:
    """The Mega form this member would become, or None. Given-as-Mega members resolve to themselves;
    otherwise a held Mega stone whose form's base matches the member's species resolves the form."""
    return mega_form_from_maps(member.get("species"), member.get("item"), own_fact, item_info, form_facts)


def select(team: dict[str, Any], *, fmt: str | None = None,
           dex_fn: Callable, item_fn: Callable,
           legality_status: str | None = None,
           keep_mega: str | None = None,
           check_grid: list[dict[str, Any]] | None = None,
           check_context: dict[str, Any] | None = None,
           filters: dict[str, Any] | None = None) -> dict[str, Any]:
    clean_filters = _normalize_filters(filters)
    members = [m for m in team.get("pokemon", []) if m.get("species")]
    fmt = (fmt or team.get("format") or "single").lower()
    pick = PICK_SIZE.get(fmt, 3)

    species = [m["species"] for m in members]
    items = sorted({m["item"] for m in members if m.get("item")})
    item_info = item_fn(items) if items else {}
    # Candidate Mega forms referenced by held stones, looked up so we can match form -> base species.
    candidate_forms = sorted({f for it in item_info.values() for f in (it.get("required_by") or [])})
    facts = dex_fn(species + candidate_forms) or {}

    # Per-member objective attributes computed once. When a member can Mega Evolve, the Mega form's
    # OWN types/speed are looked up too: a base form carrying a stone keeps its base type/speed until
    # it Megas, but Mega Evolution can change both (e.g. Mega Charizard X: Fire/Flying -> Fire/Dragon),
    # so reporting only base data would be a factual error (audit 2026-06-21). Base (as-brought) values
    # drive speed_order/types_present; the Mega delta is surfaced per mega_option.
    attrs: dict[str, dict[str, Any]] = {}
    for m in members:
        sp = m["species"]
        fact = facts.get(sp, {}) or {}
        mega_form = _mega_form_for(m, fact, item_info, facts)
        mfact = (facts.get(mega_form, {}) or {}) if mega_form else {}
        attrs[sp] = {
            "base_speed": (fact.get("stats") or {}).get("spe"),
            "types": list(fact.get("types") or []),
            "mega_form": mega_form,
            "mega_types": list(mfact.get("types") or []),
            "mega_base_speed": (mfact.get("stats") or {}).get("spe"),
        }

    idxs = list(range(len(members)))
    groups = list(combinations(idxs, pick)) if len(members) > pick else [tuple(idxs)]

    combos: list[dict[str, Any]] = []
    any_mega_changes = False
    for g in groups:
        sel = [members[i]["species"] for i in g]
        mega_options = []
        for s in sel:
            a = attrs[s]
            if not a["mega_form"]:
                continue
            opt = {"member": s, "form": a["mega_form"]}
            # The user's declared keep (build-context.keep_mega, dex-canonicalized upstream) — an
            # objective highlight so the declaration is visibly honored instead of silently ignored
            # (audit 2026-07-02: the field was accepted but consumed by nothing). It matches either
            # the member species or the Mega form name; it is a marker, NEVER a recommendation.
            if keep_mega and keep_mega in (s, a["mega_form"]):
                opt["user_keep"] = True
            # Surface the objective Mega delta only when the form actually differs from the base.
            if a["mega_types"] and a["mega_types"] != a["types"]:
                opt["form_types"] = a["mega_types"]
                any_mega_changes = True
            if a["mega_base_speed"] is not None and a["mega_base_speed"] != a["base_speed"]:
                opt["form_base_speed"] = a["mega_base_speed"]
                any_mega_changes = True
            mega_options.append(opt)
        speed_order = sorted(
            [{"member": s, "base_speed": attrs[s]["base_speed"]} for s in sel],
            key=lambda x: (-(x["base_speed"] or -1), x["member"]),
        )
        types_present = sorted({t for s in sel for t in attrs[s]["types"]})
        has_dup = len(set(sel)) < len(sel)
        combo_legal = len(g) == pick and not has_dup and legality_status != "invalid"
        entry = {
            "lineup_id": "|".join(f"{i}:{members[i]['species']}" for i in g),
            "member_slots": list(g),
            "legal_pick_complete": combo_legal,
            "members": sel,
            "mega_options": mega_options,
            "multiple_mega_brought": len(mega_options) > 1,   # legal to bring; only one may Mega in battle
            # Explicit battle-state enumeration closes the most common conceptual error: a lineup with
            # two registered stones does NOT have two active Mega forms.  These states are membership
            # facts only; matchup/check rows are not yet recomputed per active form (note below).
            "mega_activation_states": (
                [{"active_member": None, "active_form": None}]
                + [{"active_member": o["member"], "active_form": o["form"]}
                   for o in mega_options]
            ),
            "speed_order": speed_order,        # as-brought (pre-Mega) base Speed
            "types_present": types_present,    # as-brought (pre-Mega) types
        }
        # Opt-in CHECK coverage per lineup (only when the caller ran the matchup battery and passed the
        # grid). Objective per-opponent facts, reusing the whole-team roll-up restricted to this lineup —
        # never a lineup score; lineups stay in neutral name order below (design §1/§16).
        if check_grid is not None:
            cc = _combo_check_coverage(sel, check_grid, slot_indices=g)
            if cc is not None:
                verified, unverified_reasons, _ = _mega_verification(
                    mega_options, clean_filters.get("active_mega") if clean_filters else None
                )
                cc["calculation_verified"] = verified
                if unverified_reasons:
                    cc["unverified_reasons"] = unverified_reasons
                entry["check_coverage"] = cc
        if clean_filters is not None:
            entry["filter_result"] = _evaluate_combo_filters(
                entry, clean_filters, has_grid=check_grid is not None,
                pick_size=pick, legality_status=legality_status,
            )
        combos.append(entry)
    # Stable, neutral ordering (by member names) — explicitly NOT a quality ranking.
    combos.sort(key=lambda c: c["members"])
    for index, combo in enumerate(combos):
        combo["lineup_index"] = index

    # Per-option route availability across the actual 6-pick-N subsets.  This is the structural fact
    # that flat six-member evaluation hides: a second registered Mega can own exclusive lineups or be
    # brought alongside another option for preview-time choice.  Counts only; no route is ranked.
    registered_options: list[dict[str, Any]] = []
    seen_options: set[tuple[str, str]] = set()
    for combo in combos:
        for opt in combo["mega_options"]:
            key = (opt["member"], opt["form"])
            if key not in seen_options:
                seen_options.add(key)
                registered_options.append({"member": key[0], "form": key[1]})
    mega_routes = []
    for opt in registered_options:
        lineups = [c for c in combos if any(
            o["member"] == opt["member"] and o["form"] == opt["form"]
            for o in c["mega_options"])]
        exclusive = [c["lineup_index"] for c in lineups if len(c["mega_options"]) == 1]
        shared = [c["lineup_index"] for c in lineups if len(c["mega_options"]) > 1]
        mega_routes.append({
            **opt,
            "lineup_count": len(lineups),
            "exclusive_lineup_indices": exclusive,
            "shared_multi_mega_lineup_indices": shared,
        })

    # The legality note depends on whether a caller already ran `validate` and passed the verdict
    # in: the CLI does (so claiming "run validate first" would contradict the attached legality —
    # audit 2026-06-21); the bare library call does not, so it keeps the run-validate-first advice.
    if legality_status is None:
        legality_note = ("Legality is NOT re-checked by this operator: it enumerates pick subsets of the "
                         "registered team and assumes it already passed `validate`. Run validate first — "
                         "selection does not certify legality.")
    else:
        legality_note = (f"Registered-team legality was checked: status={legality_status!r} (see `legality`). "
                         "These are pick subsets of that team; selection itself certifies no legality.")
    notes = [
        f"{fmt}: bring {len(members)}, pick {pick}. Objective facts per pick subset — no strength score, "
        "no single best pick; combos are listed in a neutral order, not ranked.",
        legality_note,
        "Only ONE member may Mega Evolve per battle: a combo carrying multiple Mega stones is legal to "
        "bring (multiple_mega_brought=true), but you Mega at most one once in battle.",
        "mega_activation_states enumerates that one-active-Mega choice, and mega_routes counts each "
        "registered option's exclusive/shared lineup availability. These are structural route facts: "
        "check_coverage is still lineup-level and is NOT recomputed per active Mega state.",
        "Lead/back constraints, doubles partner synergy and full turn sequences are not modelled. "
        "speed_order uses base Speed; supplied CHECK coverage inherits the matchup battery's "
        "opponent scope and field conditions.",
    ]
    if check_grid is not None:
        notes.append(
            "each combo carries `check_coverage` from the supplied matchup battery (opt-in, ncp-grounded): per-opponent "
            "the witnessed observed floor after taking the strongest member per retained build + the "
            "HOLES (opponents no lineup member "
            "switch-in checks) + a grade COUNT. These are per-lineup FACTS — combos are still listed in a "
            "neutral name order, never ranked by coverage, and no 'best lineup' is emitted (design §1/§16). "
            "The coverage inherits the matchup battery's confidence (vs-observed-build), not selection's own.")
        if check_context and check_context.get("conditions"):
            notes.append(
                "CHECK coverage incorporates the stated field conditions in check_coverage_context. "
                "When specified, Trick Room changes equal-priority action order, not numeric Speed. "
                "speed_order remains pre-Mega base Speed, not a field-adjusted action order.")
    if any_mega_changes:
        notes.insert(3, "speed_order and types_present are the as-brought (pre-Mega) values; if a member Mega Evolves, "
                     "its post-Mega type/Speed are given on its mega_option (form_types / form_base_speed when they differ).")
    if len(members) <= pick:
        notes.append(f"team has {len(members)} <= pick {pick}; the whole team is the only selection.")

    # keep_mega echo: the declaration must be visibly honored or visibly inapplicable — never
    # silently dropped. `matched` False = it names no member/Mega-form of this team (a conflict the
    # AI should surface back to the user; context-audit will classify it later).
    keep_echo = None
    if keep_mega:
        matched = any(o.get("user_keep") for c in combos for o in c["mega_options"])
        keep_echo = {"requested": keep_mega, "matched": matched}
        if not matched:
            notes.append(f"keep_mega={keep_mega!r} matches no member / Mega form of this team — "
                         "declaration could not be applied; check the name or the team.")

    # With --with-check the output embeds ncp-grounded per-combo check_coverage (whose own lower,
    # vs-observed-build confidence lives in check_coverage_context — never selection's `high`), so the
    # evidence must not still claim "no matchup". Top-level confidence stays high: it qualifies ONLY the
    # dex enumeration facts, not the check coverage.
    assumptions = (["objective enumeration + opt-in ncp-grounded per-combo check_coverage "
                    "(its own confidence in check_coverage_context); combos never ranked"]
                   if check_grid is not None else
                   ["objective enumeration only; no matchup, no ranking"])
    legal_combos_count = sum(1 for c in combos if c.get("legal_pick_complete"))
    out = {"kind": "selection", "format": fmt, "pick_size": pick,
           "bring_size": len(members),
           "legal_pick_complete": legal_combos_count > 0,
           "legal_combos_count": legal_combos_count,
           "combos": combos, "notes": notes,
           "mega_routes": mega_routes,
           "keep_mega": keep_echo,
           "legality_checked": legality_status,
           "confidence": "high", "confidence_reason": None,
           "evidence": {"facts": [{"source": "dex", "ref": "types / base speed / Mega form+stone"}],
                        "assumptions": assumptions}}
    if clean_filters is not None:
        matched = [c for c in combos if (c.get("filter_result") or {}).get("passed")]
        out["filter_summary"] = {
            "filters_applied": clean_filters,
            "total_combos": len(combos),
            "matched_combos": len(matched),
            "matched_lineup_indices": [c["lineup_index"] for c in matched],
            "matched_lineup_ids": [c["lineup_id"] for c in matched],
            "empty": len(matched) == 0,
        }
    if check_grid is not None:
        mega_slots = {
            (r["source_index"] if isinstance(r.get("source_index"), int) and not isinstance(r.get("source_index"), bool) else idx)
            for idx, r in enumerate(check_grid)
            if isinstance(r, dict) and (
                (attrs.get(r.get("member") or "") or {}).get("mega_form")
                or r.get("member_run_form")
                or str(r.get("member") or "").startswith("Mega ")
            )
        }
        out["slot_duty"] = selection_duty.slot_check_duty(
            check_grid, pick_size=pick, mega_slots=mega_slots,
        )
        if check_context and check_context.get("opponent_scope") == "stated_roster":
            pm = _build_preview_matrix(
                combos, check_grid, pick,
                active_mega=clean_filters.get("active_mega") if clean_filters else None,
            )
            if pm is not None:
                out["preview_matrix"] = pm
    if check_grid is not None and check_context:
        out["check_coverage_context"] = check_context   # coverage confidence is not selection confidence
    return out


def _mega_label(o: dict[str, Any]) -> str:
    delta = []
    if o.get("form_types"):
        delta.append("type→" + "/".join(o["form_types"]))
    if o.get("form_base_speed") is not None:
        delta.append(f"Spe→{o['form_base_speed']}")
    keep = " [user keep]" if o.get("user_keep") else ""
    return f"{o['member']}→{o['form']}" + (f" ({', '.join(delta)})" if delta else "") + keep


def format_selection_md(d: dict[str, Any]) -> str:
    status = d.get("legality_checked")
    leg = (f"legality checked: {status}" if status else "legality assumed; run `validate` separately")
    lines = ["# " + i18n.t('sel_header', format=d['format'], bring=d['bring_size'],
                            pick=d['pick_size'], count=len(d['combos']), leg=leg)]
    if d.get("legal_pick_complete") is False:
        lines.append(
            f"> ⚠️ Roster cannot form a complete legal pick of {d['pick_size']} "
            f"(legal complete lineups: {d.get('legal_combos_count', 0)}/{len(d['combos'])})."
        )
    fs = d.get("filter_summary")
    if isinstance(fs, dict):
        lines.append(
            f"- **Filters**: `{fs.get('filters_applied')}` · "
            f"matched `{fs.get('matched_combos', 0)}/{fs.get('total_combos', len(d['combos']))}`"
            + (" (no matching legal lineups)" if fs.get("empty") else "")
        )
    for c in d["combos"]:
        head = " + ".join(c["members"])
        mega = (i18n.t('sel_mega_prefix') + " " + ", ".join(_mega_label(o) for o in c["mega_options"])
                if c["mega_options"] else i18n.t('sel_no_mega'))
        if c["multiple_mega_brought"]:
            mega += i18n.t('sel_multi_mega')
        fr = c.get("filter_result")
        fmark = ""
        if isinstance(fr, dict):
            fmark = " [MATCH]" if fr.get("passed") else " [EXCLUDED]"
        spe = ", ".join(f"{s['member']} {s['base_speed']}" for s in c["speed_order"])
        lines.append(f"- **{head}**{fmark}{mega}\n  - {i18n.t('sel_speed_order')} {spe}"
                     f"\n  - {i18n.t('sel_types')} {', '.join(c['types_present'])}")
        cc = c.get("check_coverage")
        if cc:
            dist = cc.get("grade_distribution") or {}
            holes = cc.get("holes") or []
            hole_txt = (", ".join(h["opponent"] for h in holes) if holes
                        else i18n.t('sel_chk_holes_none'))
            unv = ""
            if cc.get("calculation_verified") is False:
                unv = f" [unverified: {', '.join(cc.get('unverified_reasons') or [])}]"
            lines.append(f"  - {i18n.t('sel_chk_label')} "
                         f"C2:{dist.get('C2',0)} C1:{dist.get('C1',0)} C0:{dist.get('C0',0)}; "
                         f"{i18n.t('sel_chk_holes')} {hole_txt}{unv}")
        if isinstance(fr, dict) and not fr.get("passed"):
            wits = []
            for w in fr.get("exclusion_witnesses") or []:
                if isinstance(w, dict):
                    kind = w.get("kind", "excluded")
                    detail = (
                        ", ".join(str(x) for x in w.get("opponents") or [])
                        or (str(w.get("member")) if w.get("member") is not None else "")
                        or (str(w.get("expected")) if w.get("expected") is not None else "")
                        or ", ".join(str(x) for x in w.get("reasons") or [])
                    )
                    wits.append(f"{kind}({detail})" if detail else str(kind))
            if wits:
                lines.append(f"  - excluded by: {'; '.join(wits)}")
    duty = d.get("slot_duty")
    if isinstance(duty, dict) and isinstance(duty.get("members"), list):
        lines.append(
            f"\n## Static CHECK Duty ({duty.get('opponents_considered', 0)}/{duty.get('opponents_total', 0)} assessable; not bring rate)"
        )
        for dm in duty["members"]:
            if dm.get("unassigned"):
                lines.append(f"- **{dm.get('species')}**: no static CHECK duty")
            else:
                parts = []
                if dm.get("essential_count"):
                    parts.append(f"essential {dm['essential_count']} ({', '.join(dm.get('essential_opponents') or [])})")
                if dm.get("eligible_count"):
                    parts.append(f"replaceable {dm['eligible_count']} ({', '.join(dm.get('eligible_opponents') or [])})")
                lines.append(f"- **{dm.get('species')}**: {' · '.join(parts) or '—'}")
    pm = d.get("preview_matrix")
    if isinstance(pm, dict) and isinstance(pm.get("rows"), list):
        lines.append(
            f"\n## Bidirectional Preview Matrix ({pm.get('opponent_mode')}; opponents: {', '.join(pm.get('opponents') or [])})"
        )
        for row in pm["rows"]:
            summary = []
            for cell in row.get("cells") or []:
                opp_lbl = "+".join(cell.get("opponents") or [])
                rev = cell.get("reverse_grade_distribution") or {}
                ver = "" if cell.get("calculation_verified", True) else " [unverified]"
                rver = "" if cell.get("reverse_complete", True) else " [rev?]"
                summary.append(
                    f"vs {opp_lbl}: floor={cell.get('our_observed_floor') or '?'} / rev C2:{rev.get('C2', 0)}{ver}{rver}"
                )
            lines.append(f"- **{' + '.join(row.get('members') or [])}**: " + "; ".join(summary))
    if d.get("notes"):
        lines.append("\n## " + i18n.t('notes'))
        lines += [f"- {n}" for n in d["notes"]]
    return "\n".join(lines)
