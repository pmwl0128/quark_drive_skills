"""One completeness-gated battery for diagnosis, selection and explicit copy edits."""
from __future__ import annotations

from copy import deepcopy

from stat_keys import canonical_spreads
import selection_duty
import team_i18n as i18n
import team_views
from replace_impact import _defense_diff, _offense_diff, _roles_diff, _speed_diff


CHANGE_FIELDS = {"species", "item", "ability", "moves", "nature", "spread"}


def requirements(team: dict) -> list[dict]:
    result = []
    for slot, member in enumerate(team.get("pokemon") or []):
        missing = [key for key in ("species", "moves", "ability", "nature") if not member.get(key)]
        if not isinstance(member.get("spread"), dict) or not member["spread"]:
            missing.append("spread")
        if member.get("completeness") not in (None, "", "observed_full_set", "extracted_set"):
            missing.append("trusted_set")
        result.append({"slot": slot, "species": member.get("species"), "missing_fields": missing})
    return result


def finalize(result: dict) -> dict:
    return i18n.jsonify(canonical_spreads(result))


def check_focus(focus: dict) -> None:
    if not isinstance(focus, dict) or set(focus) - {"opponents", "members"}:
        raise ValueError("focus accepts opponents:[species] and members:[species|zero-based slot]")
    for key in ("opponents", "members"):
        values = focus.get(key, [])
        if not isinstance(values, list) or any(not (isinstance(v, str) and v.strip()) and
                not (key == "members" and type(v) is int and 0 <= v < 6) for v in values):
            raise ValueError("invalid focus targets")


def evidence(report: dict) -> list[dict]:
    """Three semantic coordinates over a full review report (read-only views, no deep copy)."""
    match = report.get("matchup") or {}
    opp_sets = match.get("opponent_sets") or {}
    entries = []
    for row in (match.get("check_coverage") or {}).get("by_opponent") or []:
        ref = {"scope": "team_floor", "opponent": row["opponent"]}
        entries.append({"ref": ref, "fact": row})
        for variant in row.get("variants") or []:
            entries.append({
                "ref": {**ref, "scope": "opponent_variant", "variant_id": variant["variant_id"]},
                "fact": {"opponent": row["opponent"], "variant": variant,
                         "set": opp_sets.get(variant["variant_id"]),
                         "coverage": row.get("coverage"),
                         "calculation_complete": row.get("calculation_complete")},
            })
    for member in match.get("members") or []:
        for cell in member.get("cells") or []:
            if cell.get("opponent_variant"):
                entries.append({
                    "ref": {"scope": "member_cell", "opponent": cell["opponent"],
                            "variant_id": cell["opponent_variant"], "member_slot": member["source_index"]},
                    "fact": {"member": member["member"], "member_run_form": member.get("member_run_form"),
                             "cell": cell},
                })
    return entries


def _opponent_refs(match: dict) -> dict[str, list[dict]]:
    """Index coordinate refs by opponent without duplicating full fact payloads."""
    by_opp: dict[str, list[dict]] = {}
    for row in (match.get("check_coverage") or {}).get("by_opponent") or []:
        opp = row["opponent"]
        bucket = by_opp.setdefault(opp, [])
        ref = {"scope": "team_floor", "opponent": opp}
        bucket.append(ref)
        for variant in row.get("variants") or []:
            bucket.append({**ref, "scope": "opponent_variant", "variant_id": variant["variant_id"]})
    for member in match.get("members") or []:
        for cell in member.get("cells") or []:
            if cell.get("opponent_variant"):
                by_opp.setdefault(cell["opponent"], []).append({
                    "scope": "member_cell", "opponent": cell["opponent"],
                    "variant_id": cell["opponent_variant"], "member_slot": member["source_index"],
                })
    return by_opp


def targets(report: dict, focus: dict) -> dict:
    check_focus(focus)
    members = report["team"].get("pokemon") or []
    match = report.get("matchup") or {}
    grid = {r["source_index"]: r for r in match.get("members") or []}
    refs_by_opp = _opponent_refs(match)
    mapped = []
    for target in focus.get("members") or []:
        slots = [i for i, member in enumerate(members) if target == i or target in
                 (member.get("species"), grid.get(i, {}).get("member_run_form"))]
        mapped.append({"target": target, "slots": slots,
                       "status": "matched" if len(slots) == 1 else "ambiguous" if slots else "not_on_team"})
    return {"members": mapped, "opponents": [{"target": name,
        "status": "mapped" if refs_by_opp.get(name) else "unavailable",
        "refs": list(refs_by_opp.get(name) or [])}
        for name in focus.get("opponents") or []]}


def review(team: dict, *, context: dict, environment: dict, validate_fn, diagnose_fn,
           matchup_fn, select_fn) -> dict:
    team = deepcopy(team)
    needed = requirements(team)
    missing = any(row["missing_fields"] for row in needed) or not team.get("pokemon")
    fmt = context.get("format") or team.get("format")
    legality = validate_fn(team)
    diagnostic = diagnose_fn(team)
    if missing:
        # Type facts can still be useful. Set-dependent absence and numeric speed are not confirmed.
        diagnostic = dict(diagnostic)
        if any(set(row["missing_fields"]) & {"moves", "trusted_set"} for row in needed):
            diagnostic["offense"] = {"skipped": "moveset evidence incomplete; no confirmed coverage gaps"}
            diagnostic["roles"] = {"skipped": "moveset evidence incomplete; no confirmed absent roles"}
        if any(set(row["missing_fields"]) & {"spread", "nature", "ability", "trusted_set"} for row in needed):
            diagnostic["speed"] = {"skipped": "speed configuration incomplete; no assumed zero-SP speeds"}
    status = ("invalid" if legality.get("status") == "invalid" else "needs_input" if missing or not fmt
              else "unknown" if legality.get("status") != "valid" else "ready")
    matchup = selection = None
    if status == "ready":
        matchup = matchup_fn(team)
        if not matchup or matchup.get("unavailable"):
            status = "calculation_unavailable"
        elif not (matchup.get("coverage") or {}).get("complete"):
            status = "partial"
        if matchup and not matchup.get("unavailable"):
            selection = select_fn(team, matchup, legality.get("status"))
    return {"kind": "review", "status": status, "team": team, "context": deepcopy(context),
            "environment": deepcopy(environment), "requirements": needed,
            "missing_format": not bool(fmt), "legality": legality, "diagnose": diagnostic,
            "matchup": matchup, "selection": selection,
            "next_step": "use static facts with their qualifications" if status == "ready" else
                         "resolve missing inputs, legality or calculation evidence before making whole-team claims",
            "note": "One battery supplies all CHECK facts. Legality and input completeness are separate. "
                    "Static checks are not battle outcomes."}


def apply_changes(team: dict, changes: list) -> tuple[dict, list[dict]]:
    if not isinstance(changes, list) or not changes:
        raise ValueError("changes must be a nonempty list of {slot,set}")
    out = deepcopy(team)
    members = out.get("pokemon") or []
    visited, ledger = set(), []
    for change in changes:
        if not isinstance(change, dict) or set(change) != {"slot", "set"}:
            raise ValueError("each change must contain exactly slot and set")
        slot, patch = change["slot"], change["set"]
        if type(slot) is not int or not 0 <= slot < len(members) or slot in visited:
            raise ValueError("change slots must be distinct valid zero-based member indices")
        if not isinstance(patch, dict) or not patch or set(patch) - CHANGE_FIELDS:
            raise ValueError("set accepts only species/item/ability/moves/nature/spread")
        visited.add(slot)
        before = deepcopy(members[slot])
        replacing = "species" in patch and patch["species"] != before.get("species")
        candidate = {} if replacing else deepcopy(before)
        # A spread is one explicit allocation, not a hidden incremental adjustment.
        candidate.update(deepcopy(patch))
        if any(candidate.get(key) != before.get(key) for key in CHANGE_FIELDS):
            candidate["completeness"] = (before.get("completeness") if not replacing and
                before.get("completeness") in ("inferred_set", "observed_species_only") else None)
            members[slot] = candidate
            ledger.append({"slot": slot, "before": before, "after": deepcopy(candidate),
                           "replaced_species": replacing})
    if not ledger:
        raise ValueError("changes do not change any member configuration")
    # Original provenance is retained in the before-report and ledger, never claimed for a new proposal.
    out["provenance"] = []
    return out, ledger


def compare(before: dict, after: dict, changes: list[dict]) -> dict:
    b, a = before["diagnose"], after["diagnose"]
    structural = {}
    for aspect, fn in (("defense", _defense_diff), ("offense", _offense_diff), ("roles", _roles_diff)):
        left, right = b.get(aspect) or {}, a.get(aspect) or {}
        structural[aspect] = ({"skipped": "one side lacks confirmed structural evidence"}
                              if left.get("skipped") or right.get("skipped") else fn(left, right))
    structural["speed"] = ({"skipped": "one side lacks speed evidence"} if
        (b.get("speed") or {}).get("skipped") or (a.get("speed") or {}).get("skipped") else
        [_speed_diff(b.get("speed") or {}, a.get("speed") or {}, row["before"]["species"], row["after"]["species"])
         for row in changes])
    b_match = before.get("matchup") or {}
    a_match = after.get("matchup") or {}
    same_conditions = (b_match.get("conditions") or {}) == (a_match.get("conditions") or {})
    left = (b_match.get("check_coverage") or {}).get("by_opponent") or []
    right = (a_match.get("check_coverage") or {}).get("by_opponent") or []
    lb, ra = {r["opponent"]: r for r in left}, {r["opponent"]: r for r in right}
    floors = []
    for name in dict.fromkeys([*lb, *ra]):
        old, new = lb.get(name), ra.get(name)
        # No cross-pool or cross-condition comparison: identical retained variants, same conditions, and full calculations required.
        comparable = bool(same_conditions and old and new and old.get("calculation_complete") and new.get("calculation_complete")
            and {v["variant_id"] for v in old.get("variants") or []} == {v["variant_id"] for v in new.get("variants") or []})
        floors.append({"opponent": name, "before": old, "after": new,
                       "comparable": comparable,
                       "same_floor": old["observed_floor"]["grade"] == new["observed_floor"]["grade"] if comparable else None})
    comparable_opps = [row["opponent"] for row in floors if row["comparable"]]
    uncompared_opps = [row["opponent"] for row in floors if not row["comparable"]]
    if b_match.get("members") and a_match.get("members"):
        pick_size = (
            (before.get("selection") or {}).get("pick_size")
            or (4 if (b_match.get("format") or (before.get("team") or {}).get("format")) == "double" else 3)
        )
        duty_diff: dict = selection_duty.compare_slot_duty(
            b_match.get("members"),
            a_match.get("members"),
            pick_size=pick_size,
            before_coverage=b_match.get("check_coverage"),
            after_coverage=a_match.get("check_coverage"),
            comparable_opponents=comparable_opps,
            uncompared_opponents=uncompared_opps,
        )
    else:
        duty_diff = {"skipped": "one side lacks matchup CHECK evidence"}
    return {"structure": structural, "opponent_floors": floors,
            "comparable_opponents": len(comparable_opps),
            "uncompared_opponents": uncompared_opps,
            "slot_duty": duty_diff,
            "note": "Net before/after structural differences reuse replace diagnostics. No score or winner; "
                    "partial calculations, condition changes, or different variant pools are not comparable."}


def _project_review_matchup(matchup: dict) -> tuple[dict, int]:
    """Review/try-specific compact matchup projection (R0-1).

    Drops the per-cell `members[].cells[]` grid (which accounts for ~86-90% of review summary
    bytes) without altering `matchup.project_matchup("summary")` used by the actual-matchup UI.
    Preserves C2/C1/C0 grade distributions, full `by_opponent` floors & coverage denominators,
    all C0/C1 holes, contested flags, and per-member headers.
    """
    members = matchup.get("members") or []
    cells_omitted = sum(len(row.get("cells") or []) for row in members if isinstance(row, dict))
    members_summary = [{
        "source_index": row.get("source_index"),
        "member": row.get("member"),
        "member_run_form": row.get("member_run_form"),
        "base_speed": row.get("base_speed"),
        "speed": row.get("speed"),
        "types": row.get("types"),
        "cells_count": len(row.get("cells") or []),
    } for row in members if isinstance(row, dict)]
    out = {k: v for k, v in matchup.items() if k not in ("members", "opponent_sets")}
    if isinstance(out.get("check_coverage"), dict):
        out["check_coverage"] = team_views.coverage(out["check_coverage"])
    out["members_summary"] = members_summary
    out["view"] = "summary"
    return out, cells_omitted


def _project_review_brief(result: dict) -> dict:
    """Ultra-compact (<3.5 KB) decision view for `review` / `try` in multi-step CLI sessions."""
    if result.get("kind") == "try":
        before = result.get("before") or {}
        after = result.get("after") or {}
        b_cov = ((before.get("matchup") or {}).get("check_coverage") or {}) if isinstance(before.get("matchup"), dict) else {}
        a_cov = ((after.get("matchup") or {}).get("check_coverage") or {}) if isinstance(after.get("matchup"), dict) else {}
        comp = result.get("comparison") or {}
        changed_floors = []
        unchanged_count = 0
        for row in (comp.get("opponent_floors") or []):
            if not isinstance(row, dict):
                continue
            if row.get("same_floor") is True:
                unchanged_count += 1
                continue
            b_fl = ((row.get("before") or {}).get("observed_floor") or {}).get("grade")
            a_fl = ((row.get("after") or {}).get("observed_floor") or {}).get("grade")
            changed_floors.append({
                "opponent": row.get("opponent"),
                "comparable": row.get("comparable"),
                "before_floor": b_fl,
                "after_floor": a_fl,
            })
        a_holes = [
            {
                "opponent": h.get("opponent"),
                "floor_grade": (h.get("observed_floor") or {}).get("grade"),
                "representative_grade": (h.get("representative") or {}).get("grade"),
            }
            for h in (a_cov.get("holes") or []) if isinstance(h, dict)
        ]
        return {
            "kind": "try",
            "status": result.get("status"),
            "changes": result.get("changes"),
            "after_legality": after.get("legality"),
            "before_grades": b_cov.get("grade_distribution"),
            "after_grades": a_cov.get("grade_distribution"),
            "after_holes": a_holes,
            "comparison": {
                "structure": comp.get("structure"),
                "slot_duty": comp.get("slot_duty"),
                "changed_opponent_floors": changed_floors,
                "unchanged_floor_count": unchanged_count,
            },
            "environment": after.get("environment") or before.get("environment"),
            "view": "brief",
        }

    diag_brief = team_views.project(result.get("diagnose") or {}, "diagnose", view="brief")
    match = result.get("matchup") if isinstance(result.get("matchup"), dict) else {}
    cov = match.get("check_coverage") if isinstance(match.get("check_coverage"), dict) else {}
    holes = [
        {
            "opponent": h.get("opponent"),
            "floor_grade": (h.get("observed_floor") or {}).get("grade"),
            "representative_grade": (h.get("representative") or {}).get("grade"),
            "witness_variant_ids": (h.get("observed_floor") or {}).get("witness_variant_ids"),
        }
        for h in (cov.get("holes") or []) if isinstance(h, dict)
    ]
    sel = result.get("selection") if isinstance(result.get("selection"), dict) else {}
    return {
        "kind": "review",
        "status": result.get("status"),
        "legality": result.get("legality"),
        "diagnose": {k: v for k, v in diag_brief.items() if k not in ("environment", "view")} if isinstance(diag_brief, dict) else diag_brief,
        "matchup": (
            {"unavailable": match.get("unavailable")}
            if match.get("unavailable")
            else {
                "top_k": match.get("top_k"),
                "grade_distribution": cov.get("grade_distribution"),
                "holes": holes,
                "slot_duty": cov.get("slot_duty"),
            }
        ) if match else None,
        "selection": {
            "pick_size": sel.get("pick_size"),
            "combos_count": len(sel.get("combos") or []) if "combos" in sel else sel.get("combos_count"),
            "mega_routes": sel.get("mega_routes"),
        } if sel else None,
        "environment": result.get("environment"),
        "view": "brief",
    }


def project(result: dict, view: str = "summary") -> dict:
    """Structural-copy summary/brief projection (R0-1): never mutates `result` (full artifact / $ref)."""
    if view == "full" or result.get("error"):
        return result
    if view == "brief":
        return _project_review_brief(result)
    out = dict(result)
    omitted: list[dict | str] = []
    if out.get("kind") == "try":
        out["before"] = project(out["before"], "summary")
        out["after"] = project(out["after"], "summary")
        comp = out.get("comparison")
        if isinstance(comp, dict):
            comp_copy = dict(comp)
            floors = []
            for row in comp.get("opponent_floors") or []:
                row_copy = dict(row)
                for side in ("before", "after"):
                    if row_copy.get(side):
                        row_copy[side] = team_views.coverage({"by_opponent": [row_copy[side]]})["by_opponent"][0]
                floors.append(row_copy)
            comp_copy["opponent_floors"] = floors
            out["comparison"] = comp_copy
        omitted = ["before/after matchup.members[].cells[]", "selection.combos", "full evidence_index facts"]
    else:
        raw_index = out.get("evidence_index") or []
        hole_opps = {
            h.get("opponent")
            for h in (((out.get("matchup") or {}).get("check_coverage") or {}).get("holes") or [])
            if isinstance(h, dict) and h.get("opponent")
        }
        kept_refs = []
        omitted_cell_refs = 0
        for entry in raw_index:
            ref = entry.get("ref") if isinstance(entry, dict) else None
            if not isinstance(ref, dict):
                continue
            if ref.get("scope") == "member_cell" and ref.get("opponent") not in hole_opps:
                omitted_cell_refs += 1
                continue
            kept_refs.append({"ref": ref})
        out["evidence_index"] = kept_refs
        out["diagnose"] = team_views.project(out["diagnose"], "diagnose")
        if isinstance(out.get("selection"), dict):
            selection = dict(out["selection"])
            combos = selection.pop("combos", [])
            selection["combos_count"] = len(combos) if isinstance(combos, list) else 0
            out["selection"] = selection
            omitted.append({"path": "/selection/combos", "count": selection["combos_count"]})
        if isinstance(out.get("matchup"), dict) and not out["matchup"].get("unavailable"):
            projected_m, cells_omitted = _project_review_matchup(out["matchup"])
            out["matchup"] = projected_m
            omitted.append({"path": "/matchup/members[].cells[]", "count": cells_omitted})
        if omitted_cell_refs:
            omitted.append({"path": "/evidence_index (C2 member_cell refs)", "count": omitted_cell_refs})
    out["view"] = "summary"
    out["projection"] = {
        "display_only": True,
        "omitted": omitted,
        "note": "Full --out artifact and session $ref retain all matchup cells, variants, selection combos, and evidence facts.",
    }
    return out
