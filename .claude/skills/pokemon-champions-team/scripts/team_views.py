"""Display projections only: retain qualifications and disclose every omitted evidence surface."""
from __future__ import annotations

from copy import deepcopy
from typing import Any

COMMANDS = frozenset({"diagnose", "select", "oppmatrix", "topmeta", "frame", "tune", "counters", "ko-scan"})
LIMITED_COMMANDS = frozenset({"oppmatrix", "topmeta", "counters", "ko-scan"})


def coverage(value: dict) -> dict:
    """Keep species floors, witnesses, completeness and exceptional variant qualifications."""
    out = dict(value)
    for key in ("holes", "by_opponent", "contested"):
        if not isinstance(out.get(key), list):
            continue
        rows = []
        for source in out[key]:
            row = dict(source)
            variants = row.pop("variants", None)
            if isinstance(variants, list):
                row["variant_count"] = len(variants)
                row["variant_qualifiers"] = [
                    {k: v for k, v in variant.items()
                     if k in {"variant_id", "grade", "c0_kind", "wall_no_ko_by", "contested_by"}}
                    for variant in variants if any(variant.get(k) for k in
                                                  ("c0_kind", "wall_no_ko_by", "contested_by"))]
            rows.append(row)
        out[key] = rows
    return out


def project_brief(value: Any, command: str | None, limit: int = 6) -> Any:
    """Ultra-compact (<4 KB) decision-preserving projection for multi-operator CLI/session workflows.

    Facts-only (zero evaluative/ranking keys); preserves legality, grades, species floors, caveats,
    and actionable configuration sets while omitting large per-cell/per-variant expansion tables.
    """
    if not isinstance(value, dict) or value.get("ok") is False or value.get("refused"):
        return value
    if command == "frame":
        draw = value.get("draw") if isinstance(value.get("draw"), dict) else None
        drawn_ids = list(draw.get("frame_ids") or []) if draw else []
        raw_skels = list(value.get("skeletons") or [])
        by_id = {s.get("frame_id"): s for s in raw_skels if isinstance(s, dict) and s.get("frame_id")}
        ordered: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for fid in drawn_ids:
            if fid in by_id and fid not in seen_ids:
                ordered.append(by_id[fid])
                seen_ids.add(fid)
        for s in raw_skels:
            if len(ordered) >= limit:
                break
            fid = s.get("frame_id")
            if fid not in seen_ids:
                ordered.append(s)
                if isinstance(fid, str):
                    seen_ids.add(fid)
        brief_skels = []
        for s in ordered[:limit]:
            cores = []
            for cc in (s.get("core_candidates") or []):
                prim = ((cc.get("grounding") or {}).get("primary") or {}) if isinstance(cc.get("grounding"), dict) else {}
                set_doc = None
                if prim:
                    sp = prim.get("spread") or prim.get("sps")
                    set_doc = {
                        "item": prim.get("item"),
                        "ability": prim.get("ability"),
                        "nature": prim.get("nature"),
                        "moves": prim.get("moves"),
                        **({"spread": sp} if sp else {}),
                    }
                cores.append({
                    "species": cc.get("species"),
                    "role": cc.get("role"),
                    "within_group_share": cc.get("within_group_share"),
                    "set": set_doc,
                })
            brief_skels.append({
                "frame_id": s.get("frame_id"),
                "group_signature": s.get("group_signature"),
                "prevalence": s.get("prevalence"),
                "core_tiers": s.get("core_tiers"),
                "flex_slots": s.get("flex_slots"),
                "confidence": s.get("confidence"),
                "core_candidates": cores,
            })
        return {
            "verdict": value.get("verdict"),
            "kind": "frame",
            "format": value.get("format"),
            "anchor": value.get("anchor"),
            "pool_size": value.get("pool_size"),
            "frames_total": value.get("frames_total"),
            "skeletons_shown": len(brief_skels),
            "fallback": value.get("fallback"),
            "thin": value.get("thin"),
            "meta_fallback": value.get("meta_fallback"),
            **({"draw_frame_ids": drawn_ids} if drawn_ids else {}),
            "skeletons": brief_skels,
            "environment": value.get("environment"),
            "view": "brief",
        }
    if command == "counters":
        def _brief_counter_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            out_rows = []
            for r in rows[:limit]:
                cand = r.get("candidate") or {}
                caveats = sorted({
                    cv
                    for pair in (r.get("answers") or [])
                    for cv in ((pair.get("check") or {}).get("caveats") or [])
                    if isinstance(cv, str)
                })
                out_rows.append({
                    "species": cand.get("species"),
                    "variant_id": cand.get("variant_id"),
                    "item": cand.get("item"),
                    "ability": cand.get("ability"),
                    "nature": cand.get("nature"),
                    "moves": cand.get("moves"),
                    "spread": cand.get("spread") or cand.get("sps"),
                    "grade": r.get("grade"),
                    "observed_floor": r.get("observed_floor"),
                    "contested": r.get("contested"),
                    **({"caveats": caveats} if caveats else {}),
                })
            return out_rows

        return {
            "kind": value.get("kind"),
            "pokemon": value.get("pokemon"),
            "format": value.get("format"),
            "top_n": value.get("top_n"),
            "coverage": value.get("coverage"),
            "c2_rows": _brief_counter_rows(value.get("rows") or []),
            "c2_total": len(value.get("rows") or []),
            "c1_rows": _brief_counter_rows(value.get("conditional_rows") or []),
            "c1_total": len(value.get("conditional_rows") or []),
            "environment": value.get("environment"),
            "view": "brief",
        }
    if command == "ko-scan":
        panels_brief = {}
        for mode, panel in (value.get("panels") or {}).items():
            groups_b = []
            for g in (panel.get("groups") or []):
                rows_b = [
                    {
                        "opponent": r.get("opponent"),
                        "variant_id": r.get("variant_id"),
                        "move": (r.get("damage") or {}).get("move"),
                        "ko": (r.get("damage") or {}).get("ko"),
                    }
                    for r in (g.get("rows") or [])[:limit]
                ]
                if rows_b:
                    groups_b.append({
                        "bucket": g.get("bucket"),
                        "qualifications": g.get("qualifications"),
                        "total": len(g.get("rows") or []),
                        "rows": rows_b,
                    })
            panels_brief[mode] = groups_b
        return {
            "kind": value.get("kind"),
            "pokemon": value.get("pokemon"),
            "format": value.get("format"),
            "top_n": value.get("top_n"),
            "panels": panels_brief,
            "environment": value.get("environment"),
            "view": "brief",
        }
    if command == "select":
        combos = value.get("combos") or []
        brief_combos = []
        for c in combos[:limit]:
            cc = c.get("check_coverage") if isinstance(c.get("check_coverage"), dict) else {}
            holes = [
                {"opponent": h.get("opponent"), "floor_grade": (h.get("observed_floor") or {}).get("grade")}
                for h in (cc.get("holes") or [])
                if isinstance(h, dict)
            ]
            brief_combos.append({
                "members": c.get("members"),
                "member_slots": c.get("member_slots"),
                "active_mega": c.get("active_mega"),
                **({"grade_distribution": cc.get("grade_distribution"), "holes": holes} if cc else {}),
            })
        out_sel: dict[str, Any] = {
            "legality": value.get("legality"),
            "format": value.get("format"),
            "pick_size": value.get("pick_size"),
            "combos_total": len(combos),
            "combos_shown": len(brief_combos),
            "mega_routes": value.get("mega_routes"),
            "combos": brief_combos,
            "environment": value.get("environment"),
            "view": "brief",
        }
        for opt_key in ("slot_duty", "filter_summary", "warnings"):
            if opt_key in value:
                out_sel[opt_key] = value[opt_key]
        if isinstance(value.get("field_plan"), dict):
            fp = dict(value["field_plan"])
            for list_k in ("lineup_coverage", "by_team", "teams"):
                if isinstance(fp.get(list_k), list) and len(fp[list_k]) > limit:
                    fp[f"{list_k}_total"] = len(fp[list_k])
                    fp[list_k] = fp[list_k][:limit]
            out_sel["field_plan"] = fp
        if isinstance(value.get("preview_matrix"), dict):
            pm = value["preview_matrix"]
            pm_rows = pm.get("rows") or []
            brief_pm_rows = []
            for pr in pm_rows[:limit]:
                cells = pr.get("cells") or []
                brief_cells = [
                    {
                        "opponent_group_index": c.get("opponent_group_index"),
                        "opponents": c.get("opponents"),
                        "our_grade_distribution": c.get("our_grade_distribution"),
                        "our_observed_floor": c.get("our_observed_floor"),
                        "our_c0_opponents": c.get("our_c0_opponents"),
                        "reverse_grade_distribution": c.get("reverse_grade_distribution"),
                        "reverse_c2_threats": c.get("reverse_c2_threats"),
                    }
                    for c in cells[:limit] if isinstance(c, dict)
                ]
                brief_pm_rows.append({
                    "lineup_index": pr.get("lineup_index"),
                    "members": pr.get("members"),
                    "cells_shown": len(brief_cells),
                    "cells_total": len(cells),
                    "cells": brief_cells,
                })
            out_sel["preview_matrix"] = {
                "opponent_mode": pm.get("opponent_mode"),
                "opponents": pm.get("opponents"),
                "rows_shown": len(brief_pm_rows),
                "rows_total": len(pm_rows),
                "rows": brief_pm_rows,
            }
        return out_sel
    if command == "tune":
        if value.get("kind") == "tune_frontier":
            reps_b = []
            for rep in (value.get("representatives") or [])[:limit]:
                fl = rep.get("flip_ledger") or {}
                flip_summary = {}
                for fkey in ("gained_survive", "lost_survive", "gained_ko", "lost_ko",
                             "gained_first_action", "lost_first_action", "speed_ties"):
                    items = fl.get(fkey) or []
                    if items:
                        flip_summary[fkey] = [
                            f"{x.get('opponent')} ({x.get('move')})" if "move" in x
                            else f"{x.get('opponent')} ({x.get('opponent_speed')})"
                            for x in items[:6]
                        ]
                        if len(items) > 6:
                            flip_summary[f"{fkey}_total"] = len(items)
                reps_b.append({
                    "labels": rep.get("labels"),
                    "spread": rep.get("spread"),
                    "total_sp": rep.get("total_sp"),
                    "speed": rep.get("speed"),
                    "survive_count": rep.get("survive_count"),
                    "survive_total": rep.get("survive_total"),
                    "ko_count": rep.get("ko_count"),
                    "ko_total": rep.get("ko_total"),
                    "outspeed_count": rep.get("outspeed_count"),
                    "outspeed_total": rep.get("outspeed_total"),
                    "deltas": rep.get("deltas"),
                    "flip_summary": flip_summary,
                })
            base = value.get("baseline") or {}
            return {
                "kind": "tune_frontier",
                "format": value.get("format"),
                "member": value.get("member"),
                "objective": value.get("objective"),
                "conditions": value.get("conditions"),
                "pool_summary": value.get("pool_summary"),
                "baseline": {k: base.get(k) for k in (
                    "spread", "total_sp", "nature", "speed",
                    "survive_count", "survive_total", "ko_count", "ko_total",
                    "outspeed_count", "outspeed_total", "strict_improvement_count",
                )},
                "representatives": reps_b,
                "nature_branches": [
                    {"nature": nb.get("nature"), "opportunity_cost": nb.get("opportunity_cost"), "frontier_count": nb.get("frontier_count")}
                    for nb in (value.get("nature_branches") or [])
                ],
                "environment": value.get("environment"),
                "view": "brief",
            }
        return project(value, "tune", limit, view="summary")
    if command == "diagnose":
        d_def = value.get("defense") or {}
        d_off = value.get("offense") or {}
        d_spd = value.get("speed") or {}
        d_rol = value.get("roles") or {}
        absent_req = [
            tag for tag, info in ((d_rol.get("coverage") or {}).items() if isinstance(d_rol, dict) else ())
            if isinstance(info, dict) and info.get("tier") == "required" and not info.get("present")
        ]
        out_diag: dict[str, Any] = {
            "weakness_concentration": d_def.get("weakness_concentration") if isinstance(d_def, dict) else None,
            "hard_gaps": d_off.get("hard_gaps") if isinstance(d_off, dict) else None,
            "thin_coverage": d_off.get("thin") if isinstance(d_off, dict) else None,
            "speed_tiers": [
                {"species": r.get("species"), "effective_speed": r.get("effective_speed") or r.get("speed")}
                for r in ((d_spd.get("tiers") or d_spd.get("members") or []) if isinstance(d_spd, dict) else [])
                if isinstance(r, dict)
            ],
            "speed_control": d_spd.get("speed_control") if isinstance(d_spd, dict) else None,
            "absent_required_roles": absent_req,
            "environment": value.get("environment"),
            "view": "brief",
        }
        if isinstance(value.get("check_coverage"), dict):
            cc = (value["check_coverage"].get("check_coverage") or value["check_coverage"])
            out_diag["grade_distribution"] = cc.get("grade_distribution")
            out_diag["holes"] = [
                {"opponent": h.get("opponent"), "floor_grade": (h.get("observed_floor") or {}).get("grade")}
                for h in (cc.get("holes") or []) if isinstance(h, dict)
            ]
        return out_diag
    if command in COMMANDS:
        return project(value, command, limit, view="summary")
    return value


def project(value: Any, command: str, limit: int = 6, *, view: str = "summary") -> Any:
    if view == "brief":
        return project_brief(value, command, limit)
    if not isinstance(value, dict) or value.get("ok") is False or value.get("refused"):
        return value
    out = deepcopy(value)
    omitted = []

    def drop(obj, key, path):
        if key in obj:
            old = obj.pop(key)
            omitted.append({"path": path + "/" + key,
                            "count": len(old) if isinstance(old, (list, dict)) else 1})

    def cap(obj, key, path):
        old = obj.get(key)
        if isinstance(old, (list, dict)) and len(old) > limit:
            obj[key] = old[:limit] if isinstance(old, list) else dict(list(old.items())[:limit])
            omitted.append({"path": path + "/" + key, "count": len(old) - limit,
                            "retained": limit, "total": len(old)})

    def compact_coverage(obj, key, path):
        if isinstance(obj.get(key), dict):
            original = obj[key]
            obj[key] = coverage(original)
            # Holes repeat complete by_opponent rows. Keep one qualified row and an exact pointer.
            opponents = original.get("by_opponent") or []
            for subset in ("holes", "contested"):
                for i, row in enumerate(original.get(subset) or []):
                    index = next((j for j, candidate in enumerate(opponents) if candidate == row), None)
                    if index is not None:
                        obj[key][subset][i] = {"opponent": row.get("opponent"),
                                               "details_ref": f"{path}/{key}/by_opponent/{index}"}
            omitted.append({"path": path + "/" + key + "/{holes,by_opponent,contested}/*/variants",
                            "replacement": "variant_count + exceptional variant_qualifiers; species floors unchanged"})
            omitted.append({"path": path + "/" + key + "/{holes,contested}",
                            "replacement": "identical by_opponent rows use details_ref JSON Pointers into this summary"})

    if command == "ko-scan":
        drop(out.get("built_for", {}), "calculation_authority", "/built_for")
        for mode, panel in out.get("panels", {}).items():
            path = "/panels/" + mode
            cap(panel, "missing", path)
            drop(panel, "outside_scan", path)
            for i, group in enumerate(panel["groups"]):
                cap(group, "rows", path + f"/groups/{i}")
                for j, row in enumerate(group["rows"]):
                    # Group qualifiers are exact, so removing their identical per-row copy is lossless.
                    for key in group["qualifications"]:
                        drop(row["damage"], key, path + f"/groups/{i}/rows/{j}/damage")
        omitted.append({"path": "/panels/*/groups/*/rows/*/damage", "replacement": "mechanical qualifications remain in each row's containing group"})
    elif command == "counters":
        drop(out.get("built_for", {}), "calculation_authority", "/built_for")
        drop(out.get("coverage", {}), "unanswered_variant_ids", "/coverage")
        for group in ("rows", "conditional_rows", "incomplete_rows"):
            cap(out, group, "")
            for i, row in enumerate(out.get(group) or []):
                for key in ("answers", "blocked_by"):
                    for j, pair in enumerate(row[key]):
                        # Keep every target build and qualifier in a displayed row, including C0 blockers.
                        check = pair.get("check") or {}
                        pair["check"] = {k: v for k, v in check.items() if k in {
                            "grade", "c1_mode", "c0_kind", "lines", "resolvability", "caveats", "caveat_details",
                            "intimidate_lane", "priority_lane"}}
                        omitted.append({"path": f"/{group}/{i}/{key}/{j}/check", "replacement": "grade, lines and all caveats/soft lanes retained"})
    elif command == "diagnose":
        check = out.get("check_coverage")
        if isinstance(check, dict):
            drop(check, "members", "/check_coverage")
            compact_coverage(check, "check_coverage", "/check_coverage")
    elif command == "select":
        for i, combo in enumerate(out.get("combos") or []):
            compact_coverage(combo, "check_coverage", f"/combos/{i}")
    elif command == "frame":
        for i, skeleton in enumerate(out.get("skeletons") or []):
            drop(skeleton, "structural_profile", f"/skeletons/{i}")
            for j, core in enumerate(skeleton.get("core_candidates") or []):
                # primary/cluster grounding remains intact; set_guidance repeats the primary set.
                drop(core, "set_guidance", f"/skeletons/{i}/core_candidates/{j}")
    elif command == "topmeta":
        cap(out, "ranking", "")
        species = out.get("species") or {}
        if len(species) > limit:
            # The counts table is name-sorted; displayed panels must belong to the displayed ranks.
            ordered = [r["name"] for r in out.get("ranking") or [] if r.get("name") in species]
            ordered.extend(name for name in species if name not in ordered)
            out["species"] = {name: species[name] for name in ordered[:limit]}
            omitted.append({"path": "/species", "count": len(species) - limit,
                            "retained": limit, "total": len(species)})
        for name, species in (out.get("species") or {}).items():
            escaped = name.replace("~", "~0").replace("/", "~1")
            for panel, facts in (species.get("panels") or {}).items():
                if isinstance(facts, dict):
                    cap(facts, "entries", f"/species/{escaped}/panels/{panel}")
    elif command == "tune":
        if out.get("kind") == "tune_frontier":
            drop(out, "frontier_points", "")
        else:
            for i, card in enumerate(out.get("cards") or []):
                # Requested result, KO tiers, assumptions, funding and nature branches stay complete.
                drop(card, "probability_lanes", f"/cards/{i}")
    elif command == "oppmatrix":
        # Raw and CHECK grids are alternative views. Do not send both copies of the same square.
        if out.get("kind") != "opponent-build-checks":
            drop(out, "check_matrix", "")
        cap(out, "summaries", "")
        for key, facts in (out.get("summaries") or {}).items():
            out["summaries"][key] = coverage(facts)
        for table in ("matrix", "row"):
            cap(out, table, "")
            if table == "matrix":
                for key, row in (out.get(table) or {}).items():
                    if isinstance(row, dict) and len(row) > limit:
                        out[table][key] = dict(list(row.items())[:limit])
                        omitted.append({"path": "/matrix/" + key.replace("~", "~0").replace("/", "~1"),
                                        "count": len(row) - limit, "retained": limit, "total": len(row)})
        # Set catalog retains complete concrete configurations for every displayed pair and witness.
        for key, facts in (out.get("summaries") or {}).items():
            omitted.append({"path": "/summaries/" + key.replace("~", "~0").replace("/", "~1") + "/variants",
                            "replacement": "species floors and exceptional variant qualifications"})
    out["view"] = "summary"
    out["projection"] = {"display_only": True, "omitted": omitted, "limit": limit,
                         "detail": "Tables retain source order, without ranking candidates. Read the full --out artifact for omitted evidence."}
    return out
