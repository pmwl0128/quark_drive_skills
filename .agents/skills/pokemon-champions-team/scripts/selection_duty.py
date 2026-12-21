#!/usr/bin/env python
"""Inclusion-minimal static CHECK duty reduction (P2) — OBJECTIVE FACTS ONLY.

Given an already-computed matchup battery (`members` grid), reduces per-member static CHECK
participation using inclusion-minimal witness sets of size 1..pick_size subject to the
one-active-Mega constraint (`len(W & mega_slots) <= 1`). Zero extra NCP calls.

For each assessed opponent `opp` (complete across all team slots and all retained variants,
with at least one variant reaching C1/C2):
  - Target vector: per retained variant `v`, the team's highest achievable CHECK grade.
  - Witness family W(opp): all inclusion-minimal subsets W (1 <= |W| <= pick_size,
    |W & mega_slots| <= 1) that achieve the positive target grades across every variant of `opp`.
  - essential_opponents: slots in intersection(W(opp)) — removing the slot drops coverage.
  - eligible_opponents : slots in union(W(opp)) - intersection(W(opp)) — mutually replaceable.
  - unassigned         : True only when opponents_considered > 0 and the slot participates in
                         neither essential nor eligible witnesses (never flags everyone when no
                         opponent is assessable).

Unassessed opponents are explicitly separated into four disjoint buckets:
  - incomplete             : missing cell / null check / calculation_complete == False
  - all_c0                 : complete, but every variant's team-best grade is C0 (no positive target)
  - mega_conflict          : solvable within pick_size without the <=1 Mega constraint, unsolvable with it
  - pick_size_insufficient : requires > pick_size distinct members even ignoring the Mega constraint

Always displayed alongside `diagnose.roles` as "static CHECK duty" (静态 CHECK 承担), NEVER
as a bring rate, pick share, or strength score.
"""
from __future__ import annotations

from itertools import combinations
from typing import Any, Iterable

MAX_ACTIVE_MEGAS = 1
_GRADE_RANK = {"C0": 0, "C1": 1, "C2": 2}
_MEGA_BOUNDARY_NOTE = (
    "Inherits selection/matchup Mega boundary: check_grid evaluates each Mega-stone holder in its "
    "registered Mega run form without recomputing base-form cells; witness subsets require at most "
    "one Mega-stone holder (len(W & mega_slots) <= 1)."
)


def _slot_key(row: dict[str, Any], fallback_idx: int) -> int:
    idx = row.get("source_index")
    if isinstance(idx, int) and not isinstance(idx, bool):
        return idx
    return fallback_idx


def _is_mega_row(row: dict[str, Any]) -> bool:
    if row.get("member_run_form"):
        return True
    name = str(row.get("member") or "")
    return name.startswith("Mega ")


def _opp_sort_key(opp: str, rank_map: dict[str, int | None]) -> tuple[int, int, str]:
    r = rank_map.get(opp)
    if isinstance(r, int) and not isinstance(r, bool):
        return (0, r, opp)
    return (1, 0, opp)


def _eval_subset_scope(
    opp_list: list[str],
    slot_ids: list[int],
    slot_species: dict[int, str],
    mega_set: set[int],
    pick_limit: int,
    opp_variants: dict[str, set[str]],
    grade_map: dict[tuple[int, str, str], int | None],
    cov_complete_map: dict[str, bool],
    rank_map: dict[str, int | None],
) -> tuple[list[str], dict[str, list[str]], dict[int, list[str]], dict[int, list[str]]]:
    """Run inclusion-minimal witness reduction over `opp_list`."""
    assessed: list[str] = []
    unassessed: dict[str, list[str]] = {
        "all_c0": [],
        "incomplete": [],
        "mega_conflict": [],
        "pick_size_insufficient": [],
    }
    essential_by_slot: dict[int, list[str]] = {s: [] for s in slot_ids}
    eligible_by_slot: dict[int, list[str]] = {s: [] for s in slot_ids}

    ordered_opps = sorted(opp_list, key=lambda o: _opp_sort_key(o, rank_map))
    distinct_species = {slot_species[s] for s in slot_ids if slot_species.get(s)}
    roster_can_pick = pick_limit > 0 and len(slot_ids) >= pick_limit and len(distinct_species) >= pick_limit
    max_k = min(pick_limit, len(slot_ids))

    for opp in ordered_opps:
        variants = sorted(opp_variants.get(opp) or ())
        if not variants or cov_complete_map.get(opp) is False:
            unassessed["incomplete"].append(opp)
            continue

        # Check every (slot, variant) cell is present and graded.
        missing = False
        target: dict[str, int] = {}
        for v in variants:
            best_rank = -1
            for s in slot_ids:
                g = grade_map.get((s, opp, v))
                if g is None:
                    missing = True
                    break
                if g > best_rank:
                    best_rank = g
            if missing:
                break
            target[v] = best_rank
        if missing:
            unassessed["incomplete"].append(opp)
            continue

        pos_variants = [v for v in variants if target[v] > 0]
        if not pos_variants:
            unassessed["all_c0"].append(opp)
            continue

        # A witness subset must be expandable to a legal pick_size lineup (Species Clause + enough slots).
        if not roster_can_pick:
            unassessed["pick_size_insufficient"].append(opp)
            continue

        # Precompute per-slot bitmask of positive variants where slot reaches target[v].
        full_mask = (1 << len(pos_variants)) - 1
        slot_mask: dict[int, int] = {}
        for s in slot_ids:
            mask = 0
            for bit, v in enumerate(pos_variants):
                if grade_map[(s, opp, v)] >= target[v]:
                    mask |= 1 << bit
            slot_mask[s] = mask

        # Only slots contributing to at least one positive variant can belong to a minimal witness.
        useful_slots = [s for s in slot_ids if slot_mask[s] != 0]

        def _find_minimal(enforce_mega: bool) -> list[frozenset[int]]:
            found: list[frozenset[int]] = []
            for k in range(1, min(max_k, len(useful_slots)) + 1):
                for comb in combinations(useful_slots, k):
                    if enforce_mega and sum(1 for s in comb if s in mega_set) > MAX_ACTIVE_MEGAS:
                        continue
                    if len({slot_species[s] for s in comb if slot_species.get(s)}) < len(comb):
                        continue
                    cset = frozenset(comb)
                    if any(prev.issubset(cset) for prev in found):
                        continue
                    union_mask = 0
                    for s in comb:
                        union_mask |= slot_mask[s]
                    if union_mask == full_mask:
                        found.append(cset)
            return found

        minimal = _find_minimal(enforce_mega=True)
        if not minimal:
            # Distinguish Mega mutual exclusion vs pick_size insufficiency.
            relaxed = _find_minimal(enforce_mega=False)
            if relaxed:
                unassessed["mega_conflict"].append(opp)
            else:
                unassessed["pick_size_insufficient"].append(opp)
            continue

        assessed.append(opp)
        inter = set.intersection(*(set(w) for w in minimal))
        union = set.union(*(set(w) for w in minimal))
        elig = union - inter
        for s in sorted(inter):
            essential_by_slot[s].append(opp)
        for s in sorted(elig):
            eligible_by_slot[s].append(opp)

    return assessed, unassessed, essential_by_slot, eligible_by_slot


def slot_check_duty(
    members_grid: list[dict[str, Any]] | None,
    *,
    pick_size: int,
    check_coverage: dict[str, Any] | None = None,
    mega_slots: Iterable[int] | None = None,
    weak_opponents: Iterable[str] | None = None,
    allowed_opponents: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Compute inclusion-minimal static CHECK duty per team slot over an existing matchup grid."""
    rows = [r for r in (members_grid or []) if isinstance(r, dict)]
    pick_limit = max(0, int(pick_size or 0))

    # Normalize member descriptors by stable slot identity (never positional array padding).
    slot_meta: dict[int, dict[str, Any]] = {}
    for fallback_idx, row in enumerate(rows):
        sk = _slot_key(row, fallback_idx)
        slot_meta[sk] = {
            "slot": sk,
            "source_id": row.get("source_id"),
            "species": str(row.get("member") or ""),
            "run_form": row.get("member_run_form"),
            "_row": row,
        }
    slot_ids = sorted(slot_meta)

    if mega_slots is not None:
        mega_set = {int(s) for s in mega_slots if int(s) in slot_meta}
    else:
        mega_set = {sk for sk in slot_ids if _is_mega_row(slot_meta[sk]["_row"])}

    allowed_set = set(allowed_opponents) if allowed_opponents is not None else None

    opp_variants: dict[str, set[str]] = {}
    rank_map: dict[str, int | None] = {}
    grade_map: dict[tuple[int, str, str], int | None] = {}

    for sk in slot_ids:
        row = slot_meta[sk]["_row"]
        for cell in row.get("cells") or []:
            if not isinstance(cell, dict):
                continue
            opp = cell.get("opponent")
            if not opp:
                continue
            if allowed_set is not None and opp not in allowed_set:
                continue
            vid = str(cell.get("opponent_variant") or opp)
            opp_variants.setdefault(opp, set()).add(vid)
            ur = cell.get("usage_rank")
            if opp not in rank_map or (rank_map[opp] is None and ur is not None):
                rank_map[opp] = ur
            chk = cell.get("check")
            grade = chk.get("grade") if isinstance(chk, dict) else None
            rank_val = _GRADE_RANK.get(grade) if isinstance(grade, str) else None
            grade_map[(sk, opp, vid)] = rank_val

    cov_complete_map: dict[str, bool] = {}
    if isinstance(check_coverage, dict):
        for brow in check_coverage.get("by_opponent") or []:
            if not isinstance(brow, dict) or not brow.get("opponent"):
                continue
            opp = brow["opponent"]
            if allowed_set is not None and opp not in allowed_set:
                continue
            if opp not in opp_variants:
                opp_variants[opp] = {
                    str(v.get("variant_id")) for v in (brow.get("variants") or [])
                    if isinstance(v, dict) and v.get("variant_id")
                }
            if opp not in rank_map or rank_map[opp] is None:
                rank_map[opp] = brow.get("usage_rank")
            if "calculation_complete" in brow:
                cov_complete_map[opp] = bool(brow["calculation_complete"])

    all_opps = sorted(opp_variants, key=lambda o: _opp_sort_key(o, rank_map))

    if not slot_ids or pick_limit <= 0:
        return {
            "pick_size": pick_limit,
            "opponents_total": len(all_opps),
            "opponents_considered": 0,
            "assessed_opponents": [],
            "members": [],
            "unassessed": {
                "all_c0": [],
                "incomplete": list(all_opps),
                "mega_conflict": [],
                "pick_size_insufficient": [],
            },
            "mega_boundary": {
                "max_active_megas": MAX_ACTIVE_MEGAS,
                "mega_slots": sorted(mega_set),
                "note": _MEGA_BOUNDARY_NOTE,
            },
            "note": (
                "Static CHECK duty (inclusion-minimal witness sets, zero extra NCP). "
                "Always read alongside team roles; never a bring rate or strength score."
            ),
        }

    slot_species = {sk: str(slot_meta[sk].get("species") or "") for sk in slot_ids}
    assessed, unassessed, ess_map, elig_map = _eval_subset_scope(
        all_opps, slot_ids, slot_species, mega_set, pick_limit,
        opp_variants, grade_map, cov_complete_map, rank_map,
    )
    considered = len(assessed)

    members_out: list[dict[str, Any]] = []
    for sk in slot_ids:
        meta = slot_meta[sk]
        ess = ess_map[sk]
        elig = elig_map[sk]
        entry: dict[str, Any] = {
            "slot": sk,
            "species": meta["species"],
            "run_form": meta["run_form"],
            "opponents_considered": considered,
            "essential_count": len(ess),
            "essential_opponents": ess,
            "eligible_count": len(elig),
            "eligible_opponents": elig,
            # Only flag unassigned when at least one opponent is assessable.
            "unassigned": bool(considered > 0 and not ess and not elig),
        }
        if meta["source_id"] is not None:
            entry["source_id"] = meta["source_id"]
        members_out.append(entry)

    out: dict[str, Any] = {
        "pick_size": pick_limit,
        "opponents_total": len(all_opps),
        "opponents_considered": considered,
        "assessed_opponents": assessed,
        "members": members_out,
        "unassessed": unassessed,
        "mega_boundary": {
            "max_active_megas": MAX_ACTIVE_MEGAS,
            "mega_slots": sorted(mega_set),
            "note": _MEGA_BOUNDARY_NOTE,
        },
        "note": (
            "Static CHECK duty (inclusion-minimal witness sets over 1..pick_size legal subsets with "
            "<=1 active Mega; zero extra NCP). Read alongside roles — support/speed-control slots "
            "naturally carry low static 1v1 CHECK duty; never a bring rate or strength score."
        ),
    }

    if weak_opponents is not None:
        weak_targets = sorted(
            {str(o) for o in weak_opponents if o in opp_variants},
            key=lambda o: _opp_sort_key(o, rank_map),
        )
        w_assessed, w_unassessed, w_ess, w_elig = _eval_subset_scope(
            weak_targets, slot_ids, slot_species, mega_set, pick_limit,
            opp_variants, grade_map, cov_complete_map, rank_map,
        )
        w_considered = len(w_assessed)
        w_members: list[dict[str, Any]] = []
        for sk in slot_ids:
            meta = slot_meta[sk]
            ess = w_ess[sk]
            elig = w_elig[sk]
            w_entry: dict[str, Any] = {
                "slot": sk,
                "species": meta["species"],
                "run_form": meta["run_form"],
                "weak_considered": w_considered,
                "essential_count": len(ess),
                "essential_opponents": ess,
                "eligible_count": len(elig),
                "eligible_opponents": elig,
                "unassigned": bool(w_considered > 0 and not ess and not elig),
            }
            if meta["source_id"] is not None:
                w_entry["source_id"] = meta["source_id"]
            w_members.append(w_entry)
        out["weak_opponents_duty"] = {
            "weak_targets": weak_targets,
            "weak_considered": w_considered,
            "unassessed": w_unassessed,
            "members": w_members,
        }

    return out


def weak_opponents_from_coverage(check_coverage: dict[str, Any] | None) -> list[str]:
    """Return opponents whose observed_floor is C0 or C1 (used to anchor before/after weak_opponents_duty)."""
    if not isinstance(check_coverage, dict):
        return []
    out: list[str] = []
    for row in check_coverage.get("by_opponent") or []:
        if not isinstance(row, dict) or not row.get("opponent"):
            continue
        grade = (row.get("observed_floor") or {}).get("grade")
        if grade in ("C0", "C1"):
            out.append(row["opponent"])
    return out


def compare_slot_duty(
    before_grid: list[dict[str, Any]] | None,
    after_grid: list[dict[str, Any]] | None,
    *,
    pick_size: int,
    before_coverage: dict[str, Any] | None = None,
    after_coverage: dict[str, Any] | None = None,
    comparable_opponents: Iterable[str] | None = None,
    uncompared_opponents: Iterable[str] | None = None,
    before_mega_slots: Iterable[int] | None = None,
    after_mega_slots: Iterable[int] | None = None,
    before_weak_opponents: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Compare static CHECK duty before vs after a team change on comparable opponents only.

    Opponents whose variant pool or calculation completeness changed belong in `uncompared_opponents`
    and are strictly excluded from before/after duty deltas. `weak_opponents_duty` is anchored to
    pre-change C0/C1 opponents (within `comparable_opponents`).
    """
    uncomp_reasons: dict[str, str] = {}
    if comparable_opponents is None or uncompared_opponents is None:
        # Derive comparability directly from coverage rows (same rule as team_review.compare).
        b_rows = {
            r["opponent"]: r
            for r in ((before_coverage or {}).get("by_opponent") or [])
            if isinstance(r, dict) and r.get("opponent")
        }
        a_rows = {
            r["opponent"]: r
            for r in ((after_coverage or {}).get("by_opponent") or [])
            if isinstance(r, dict) and r.get("opponent")
        }
        comp_list: list[str] = []
        uncomp_list: list[str] = []
        for opp in dict.fromkeys([*b_rows, *a_rows]):
            old, new = b_rows.get(opp), a_rows.get(opp)
            if not old or not new:
                uncomp_list.append(opp)
                uncomp_reasons[opp] = "opponent_pool_changed"
            elif not old.get("calculation_complete") or not new.get("calculation_complete"):
                uncomp_list.append(opp)
                uncomp_reasons[opp] = "incomplete_coverage"
            elif ({v["variant_id"] for v in old.get("variants") or []}
                  != {v["variant_id"] for v in new.get("variants") or []}):
                uncomp_list.append(opp)
                uncomp_reasons[opp] = "variant_pool_changed"
            else:
                comp_list.append(opp)
    else:
        comp_list = list(dict.fromkeys(comparable_opponents))
        uncomp_list = list(dict.fromkeys(uncompared_opponents))

    # Detect per-slot incompleteness on EITHER side so an incomplete side moves the opponent into
    # uncompared_opponents instead of fabricating essential_lost / essential_gained (audit #05).
    probe_before = slot_check_duty(
        before_grid, pick_size=pick_size, check_coverage=before_coverage,
        mega_slots=before_mega_slots, allowed_opponents=comp_list,
    )
    probe_after = slot_check_duty(
        after_grid, pick_size=pick_size, check_coverage=after_coverage,
        mega_slots=after_mega_slots, allowed_opponents=comp_list,
    )
    incomplete_before = set((probe_before.get("unassessed") or {}).get("incomplete") or [])
    incomplete_after = set((probe_after.get("unassessed") or {}).get("incomplete") or [])
    slot_incomplete = incomplete_before | incomplete_after
    if slot_incomplete:
        for opp in comp_list:
            if opp in slot_incomplete:
                if opp not in uncomp_list:
                    uncomp_list.append(opp)
                if opp in incomplete_before and opp in incomplete_after:
                    uncomp_reasons[opp] = "slot_cell_incomplete_both"
                elif opp in incomplete_before:
                    uncomp_reasons[opp] = "slot_cell_incomplete_before"
                else:
                    uncomp_reasons[opp] = "slot_cell_incomplete_after"
        comp_list = [o for o in comp_list if o not in slot_incomplete]

    if before_weak_opponents is None:
        anchor_raw = weak_opponents_from_coverage(before_coverage)
    else:
        anchor_raw = list(before_weak_opponents)
    comp_set = set(comp_list)
    weak_anchor = [o for o in dict.fromkeys(anchor_raw) if o in comp_set]

    before_duty = slot_check_duty(
        before_grid,
        pick_size=pick_size,
        check_coverage=before_coverage,
        mega_slots=before_mega_slots,
        weak_opponents=weak_anchor,
        allowed_opponents=comp_list,
    )
    after_duty = slot_check_duty(
        after_grid,
        pick_size=pick_size,
        check_coverage=after_coverage,
        mega_slots=after_mega_slots,
        weak_opponents=weak_anchor,
        allowed_opponents=comp_list,
    )

    b_by_slot = {m["slot"]: m for m in before_duty.get("members") or []}
    a_by_slot = {m["slot"]: m for m in after_duty.get("members") or []}
    bw_by_slot = {
        m["slot"]: m
        for m in ((before_duty.get("weak_opponents_duty") or {}).get("members") or [])
    }
    aw_by_slot = {
        m["slot"]: m
        for m in ((after_duty.get("weak_opponents_duty") or {}).get("members") or [])
    }

    slot_deltas: list[dict[str, Any]] = []
    for sk in sorted(set(b_by_slot) | set(a_by_slot)):
        bm = b_by_slot.get(sk) or {}
        am = a_by_slot.get(sk) or {}
        b_ess = list(bm.get("essential_opponents") or [])
        a_ess = list(am.get("essential_opponents") or [])
        b_elig = list(bm.get("eligible_opponents") or [])
        a_elig = list(am.get("eligible_opponents") or [])
        b_ess_set, a_ess_set = set(b_ess), set(a_ess)
        b_elig_set, a_elig_set = set(b_elig), set(a_elig)

        bw = bw_by_slot.get(sk) or {}
        aw = aw_by_slot.get(sk) or {}
        bw_ess_set = set(bw.get("essential_opponents") or [])
        bw_elig_set = set(bw.get("eligible_opponents") or [])
        weak_ess_gained = [o for o in (aw.get("essential_opponents") or []) if o not in bw_ess_set]
        weak_elig_gained = [o for o in (aw.get("eligible_opponents") or []) if o not in bw_elig_set]

        slot_deltas.append({
            "slot": sk,
            "before_species": bm.get("species"),
            "after_species": am.get("species"),
            "before_run_form": bm.get("run_form"),
            "after_run_form": am.get("run_form"),
            "essential_before": len(b_ess),
            "essential_after": len(a_ess),
            "essential_gained": [o for o in a_ess if o not in b_ess_set],
            "essential_lost": [o for o in b_ess if o not in a_ess_set],
            "eligible_before": len(b_elig),
            "eligible_after": len(a_elig),
            "eligible_gained": [o for o in a_elig if o not in b_elig_set],
            "eligible_lost": [o for o in b_elig if o not in a_elig_set],
            "unassigned_before": bool(bm.get("unassigned")),
            "unassigned_after": bool(am.get("unassigned")),
            "weak_essential_gained": weak_ess_gained,
            "weak_eligible_gained": weak_elig_gained,
        })

    return {
        "pick_size": max(0, int(pick_size or 0)),
        "comparable_opponents": len(comp_list),
        "uncompared_opponents": uncomp_list,
        **({"uncompared_reasons": uncomp_reasons} if uncomp_reasons else {}),
        "weak_opponents_anchor": weak_anchor,
        "before": before_duty,
        "after": after_duty,
        "slot_deltas": slot_deltas,
        "note": (
            "Before/after static CHECK duty over comparable opponents only (identical retained "
            "variant pools and complete calculations). weak_opponents_duty is anchored to pre-change "
            "C0/C1 opponents; uncompared_opponents are excluded from deltas."
        ),
    }
