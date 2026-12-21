#!/usr/bin/env python
"""Unified deterministic pre-match Bring Sheet renderer (P3b) — FACTS ONLY.

Accepts canonical team-skill JSON outputs (`review`, `try`, `diagnose`, `matchup`,
`slate-evaluate`, or plain `team-json`) and produces a self-contained offline Markdown Bring Sheet
with:
  - Five-tuple reproducibility watermark (`season`, `rule`, `as_of`, `source_fingerprints`,
    `calc_engine_digest`) — missing metadata is explicitly flagged as incomplete and NEVER
    backfilled with current live values.
  - Canonical input digest (`input_digest`) binding roster, opponents/variants, conditions,
    filters, top-K, and operator version so changing any input deterministically invalidates it.
  - Registered roster & SP table (private provenance/paths/nicknames stripped; missing team
    explicitly disclosed rather than fabricated from species names).
  - Speed lines (normal & Trick Room order when present).
  - Route-scoped guaranteed OHKO exposures and raw damage `ko_caveats` (no silent truncation;
    explicitly distinguishes uncomputed/pruned summaries from computed zero).
  - Static CHECK coverage + P2 `slot_duty` (paired with `roles` when available, never called bring rate).
  - P3a selection facts (neutral order, legal vs enumerated count, applied filters & witnesses,
    Mega routes, preview summary; never fabricates recommended leads or turn sequences).
  - Explicitly separated non-authoritative sections for user notes and AI prose.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

OPERATOR_VERSION = "bring-sheet-v1"
_STAT_ORDER = (("hp", "HP"), ("atk", "Atk"), ("def", "Def"), ("spa", "SpA"), ("spd", "SpD"), ("spe", "Spe"))


def _clean_members(team: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Strip private provenance/nicknames/paths and return canonical member dicts."""
    if not isinstance(team, dict):
        return []
    out: list[dict[str, Any]] = []
    for raw in team.get("pokemon") or []:
        if not isinstance(raw, dict) or not raw.get("species"):
            continue
        spread = raw.get("spread") if isinstance(raw.get("spread"), dict) else {}
        clean_spread = {
            k: int(spread[k])
            for k, _ in _STAT_ORDER
            if isinstance(spread.get(k), (int, float)) and not isinstance(spread.get(k), bool) and int(spread[k]) > 0
        }
        out.append({
            "species": str(raw["species"]),
            "item": str(raw["item"]) if raw.get("item") else None,
            "ability": str(raw["ability"]) if raw.get("ability") else None,
            "nature": str(raw["nature"]) if raw.get("nature") else None,
            "moves": [str(m) for m in (raw.get("moves") or []) if isinstance(m, str) and m.strip()][:4],
            "spread": clean_spread,
        })
    return out


def _format_spread(spread: dict[str, int]) -> str:
    parts = [f"{label} {spread[k]}" for k, label in _STAT_ORDER if spread.get(k, 0) > 0]
    return " / ".join(parts) if parts else "—"


def _normalize_as_of(raw: Any) -> str | dict[str, str] | None:
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if isinstance(raw, dict):
        cleaned = {
            str(k): str(v).strip()
            for k, v in sorted(raw.items())
            if isinstance(v, str) and v.strip()
        }
        return cleaned if cleaned else None
    return None


def _extract_watermark(doc: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Extract 5-tuple watermark strictly from the artifact itself — NEVER backfill live values."""
    env = doc.get("environment") if isinstance(doc.get("environment"), dict) else {}
    season = env.get("season") or env.get("data_season")
    rule = env.get("rule") or env.get("data_rule")
    as_of = _normalize_as_of(
        env.get("as_of")
        if env.get("as_of") is not None
        else (env.get("asOf") or env.get("updated_at") or env.get("generated_at"))
    )
    src_fp = env.get("source_fingerprints") or env.get("sourceFingerprints")
    eng_digest = (
        env.get("calc_engine_digest")
        or env.get("calcEngineDigest")
        or env.get("engine_digest")
    )
    digest_scope = env.get("calc_engine_digest_scope") or ("artifact" if eng_digest else None)

    wm = {
        "season": str(season) if isinstance(season, str) and season.strip() else None,
        "rule": str(rule) if isinstance(rule, str) and rule.strip() else None,
        "as_of": as_of,
        "source_fingerprints": src_fp if isinstance(src_fp, dict) and src_fp else None,
        "calc_engine_digest": str(eng_digest) if isinstance(eng_digest, str) and eng_digest.strip() else None,
        "calc_engine_digest_scope": digest_scope,
    }
    missing = [
        k for k in ("season", "rule", "as_of", "source_fingerprints", "calc_engine_digest")
        if not wm[k]
    ]
    return wm, missing


def _unwrap_doc(doc: dict[str, Any], candidate_index: int | None = None) -> dict[str, Any]:
    """Normalize review / try / diagnose / matchup / slate-evaluate / team-json into unified sections."""
    kind = str(doc.get("kind") or "")
    source_kind = kind or ("team-json" if isinstance(doc.get("pokemon"), list) else "diagnose")

    if kind == "try" and isinstance(doc.get("after"), dict):
        inner = _unwrap_doc(doc["after"])
        if not inner["raw_env"] and isinstance(doc.get("environment"), dict):
            inner["raw_env"] = doc["environment"]
        inner["source_kind"] = "try"
        return inner

    if kind == "slate-evaluate":
        cands = doc.get("candidates")
        if not isinstance(cands, list) or not cands:
            raise ValueError("slate-evaluate artifact contains no candidates")
        survivors = doc.get("survivors") or []
        chosen_idx = candidate_index if candidate_index is not None else (survivors[0] if survivors else 0)
        if not isinstance(chosen_idx, int) or isinstance(chosen_idx, bool) or not (0 <= chosen_idx < len(cands)):
            raise ValueError(f"candidate index {chosen_idx} out of range (0..{len(cands) - 1})")
        cand = cands[chosen_idx]
        if not isinstance(cand, dict):
            raise ValueError(f"candidate {chosen_idx} is not a valid object")
        team = cand.get("team") if isinstance(cand.get("team"), dict) else None
        mr = cand.get("matchup_risk") if isinstance(cand.get("matchup_risk"), dict) else {}
        sel = cand.get("selection") if isinstance(cand.get("selection"), dict) else None
        prof = cand.get("structural_profile") if isinstance(cand.get("structural_profile"), dict) else {}
        return {
            "source_kind": "slate-evaluate",
            "format": str(doc.get("format") or (team or {}).get("format") or "single"),
            "team": team,
            "team_present": bool(team and isinstance(team.get("pokemon"), list) and team["pokemon"]),
            "species_hints": [str(s) for s in (cand.get("species") or []) if isinstance(s, str)],
            "legality": cand.get("legality") if isinstance(cand.get("legality"), dict) else None,
            "speed_order": prof.get("speed_lines") if isinstance(prof.get("speed_lines"), list) else [],
            "speed_order_tr": [],
            "roles": None,
            "check_coverage": mr.get("check_coverage") if isinstance(mr.get("check_coverage"), dict) else None,
            "slot_duty": (sel or {}).get("slot_duty") if isinstance(sel, dict) else None,
            "selection": sel,
            "matchup_members": None,
            "ohko_on_us": mr.get("opponents_with_guaranteed_ohko_on_us") if isinstance(mr.get("opponents_with_guaranteed_ohko_on_us"), dict) else None,
            "ohko_computed": isinstance(mr.get("opponents_with_guaranteed_ohko_on_us"), dict),
            "conditions": mr.get("conditions"),
            "opponent_scope": mr.get("opponent_scope"),
            "top_k": mr.get("top_k"),
            "raw_env": doc.get("environment") if isinstance(doc.get("environment"), dict) else {},
            "ai_notes": [],
        }

    if kind == "review":
        team = doc.get("team") if isinstance(doc.get("team"), dict) else None
        diag = doc.get("diagnose") if isinstance(doc.get("diagnose"), dict) else {}
        match = doc.get("matchup") if isinstance(doc.get("matchup"), dict) else {}
        sel = doc.get("selection") if isinstance(doc.get("selection"), dict) else None
        cov = match.get("check_coverage") if isinstance(match.get("check_coverage"), dict) else None
        spd = diag.get("speed") if isinstance(diag.get("speed"), dict) else {}
        members_grid = match.get("members") if isinstance(match.get("members"), list) else None
        return {
            "source_kind": "review",
            "format": str((team or {}).get("format") or match.get("format") or "single"),
            "team": team,
            "team_present": bool(team and isinstance(team.get("pokemon"), list) and team["pokemon"]),
            "species_hints": [],
            "legality": doc.get("legality") if isinstance(doc.get("legality"), dict) else None,
            "speed_order": spd.get("order") or [],
            "speed_order_tr": spd.get("order_under_trick_room") or [],
            "roles": diag.get("roles") if isinstance(diag.get("roles"), dict) else None,
            "check_coverage": cov,
            "slot_duty": (sel or {}).get("slot_duty") or (cov or {}).get("slot_duty"),
            "selection": sel,
            "field_plan": match.get("field_plan") if isinstance(match.get("field_plan"), dict) else None,
            "matchup_members": members_grid,
            "ohko_on_us": None,
            "ohko_computed": bool(members_grid and any(isinstance(r, dict) and r.get("cells") for r in members_grid)),
            "conditions": match.get("conditions"),
            "opponent_scope": match.get("opponent_scope"),
            "top_k": match.get("top_k") or doc.get("top_k_requested"),
            "raw_env": doc.get("environment") if isinstance(doc.get("environment"), dict) else {},
            "ai_notes": [],
        }

    if kind == "matchup":
        members_grid = doc.get("members") if isinstance(doc.get("members"), list) else []
        cov = doc.get("check_coverage") if isinstance(doc.get("check_coverage"), dict) else None
        sel = doc.get("selection") if isinstance(doc.get("selection"), dict) else None
        team = doc.get("team") if isinstance(doc.get("team"), dict) else None
        species_hints = [str(r.get("member")) for r in members_grid if isinstance(r, dict) and r.get("member")]
        speed_order = sorted(
            [{"species": r.get("member_run_form") or r.get("member"), "speed": r.get("speed")}
             for r in members_grid if isinstance(r, dict) and r.get("member")],
            key=lambda x: (-(x["speed"] if isinstance(x["speed"], (int, float)) else -1), str(x["species"])),
        )
        return {
            "source_kind": "matchup",
            "format": str(doc.get("format") or (team or {}).get("format") or "single"),
            "team": team,
            "team_present": bool(team and isinstance(team.get("pokemon"), list) and team["pokemon"]),
            "species_hints": species_hints,
            "legality": None,
            "speed_order": speed_order,
            "speed_order_tr": [],
            "roles": None,
            "check_coverage": cov,
            "slot_duty": (cov or {}).get("slot_duty") or (sel or {}).get("slot_duty"),
            "selection": sel,
            "field_plan": doc.get("field_plan") if isinstance(doc.get("field_plan"), dict) else None,
            "matchup_members": members_grid,
            "ohko_on_us": None,
            "ohko_computed": any(isinstance(r, dict) and r.get("cells") for r in members_grid),
            "conditions": doc.get("conditions"),
            "opponent_scope": doc.get("opponent_scope"),
            "top_k": doc.get("top_k"),
            "raw_env": doc.get("environment") if isinstance(doc.get("environment"), dict) else {},
            "ai_notes": [],
        }

    # selection output
    if kind == "selection":
        team = doc.get("team") if isinstance(doc.get("team"), dict) else None
        cc_ctx = doc.get("check_coverage_context") if isinstance(doc.get("check_coverage_context"), dict) else {}
        return {
            "source_kind": "selection",
            "format": str(doc.get("format") or (team or {}).get("format") or "single"),
            "team": team,
            "team_present": bool(team and isinstance(team.get("pokemon"), list) and team["pokemon"]),
            "species_hints": [],
            "legality": None,
            "speed_order": [],
            "speed_order_tr": [],
            "roles": None,
            "check_coverage": None,
            "slot_duty": doc.get("slot_duty") if isinstance(doc.get("slot_duty"), dict) else None,
            "selection": doc,
            "field_plan": doc.get("field_plan") if isinstance(doc.get("field_plan"), dict) else None,
            "matchup_members": None,
            "ohko_on_us": None,
            "ohko_computed": False,
            "conditions": doc.get("conditions") or cc_ctx.get("conditions"),
            "opponent_scope": doc.get("opponent_scope") or cc_ctx.get("opponent_scope"),
            "top_k": doc.get("top_k") if doc.get("top_k") is not None else cc_ctx.get("top_k"),
            "raw_env": doc.get("environment") if isinstance(doc.get("environment"), dict) else {},
            "ai_notes": [],
        }

    # diagnose output or bare team-json
    team = doc.get("team") if isinstance(doc.get("team"), dict) else (doc if isinstance(doc.get("pokemon"), list) else None)
    cc_wrap = doc.get("check_coverage") if isinstance(doc.get("check_coverage"), dict) else {}
    cov = cc_wrap.get("check_coverage") if isinstance(cc_wrap.get("check_coverage"), dict) else (cc_wrap if cc_wrap.get("by_opponent") else None)
    spd = doc.get("speed") if isinstance(doc.get("speed"), dict) else {}
    members_grid = cc_wrap.get("members") if isinstance(cc_wrap.get("members"), list) else None
    return {
        "source_kind": source_kind,
        "format": str((team or {}).get("format") or cc_wrap.get("format") or "single"),
        "team": team,
        "team_present": bool(team and isinstance(team.get("pokemon"), list) and team["pokemon"]),
        "species_hints": [
            str(r.get("species"))
            for r in (spd.get("members") or spd.get("order") or [])
            if isinstance(r, dict) and r.get("species")
        ],
        "legality": doc.get("legality") if isinstance(doc.get("legality"), dict) else None,
        "speed_order": spd.get("order") or [],
        "speed_order_tr": spd.get("order_under_trick_room") or [],
        "roles": doc.get("roles") if isinstance(doc.get("roles"), dict) else None,
        "check_coverage": cov,
        "slot_duty": (cov or {}).get("slot_duty"),
        "selection": doc.get("selection") if isinstance(doc.get("selection"), dict) else None,
        "matchup_members": members_grid,
        "ohko_on_us": None,
        "ohko_computed": bool(members_grid and any(isinstance(r, dict) and r.get("cells") for r in members_grid)),
        "conditions": cc_wrap.get("conditions"),
        "opponent_scope": cc_wrap.get("opponent_scope"),
        "top_k": cc_wrap.get("top_k"),
        "raw_env": doc.get("environment") if isinstance(doc.get("environment"), dict) else {},
        "ai_notes": [str(doc["explanation"])] if isinstance(doc.get("explanation"), str) and doc["explanation"].strip() else [],
    }


def _caveat_labels(side_dmg: Any) -> list[str]:
    if not isinstance(side_dmg, dict):
        return []
    out: list[str] = []
    for cav in side_dmg.get("ko_caveats") or []:
        if not isinstance(cav, dict):
            continue
        label = f"{cav.get('code') or 'caveat'}: {cav.get('cause') or cav.get('note') or ''}".strip(": ")
        if label and label not in out:
            out.append(label)
    return out


def _collect_ohko_and_caveats(info: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract guaranteed incoming OHKO routes and route-scoped raw damage ko_caveats."""
    ohkos: list[dict[str, Any]] = []
    route_caveats: list[dict[str, Any]] = []
    seen_route_cav: set[tuple[str, str, str, str, str]] = set()

    if isinstance(info.get("ohko_on_us"), dict):
        for opp, rows in sorted(info["ohko_on_us"].items()):
            for r in rows or []:
                if isinstance(r, dict):
                    ohkos.append({
                        "opponent": opp,
                        "member": r.get("member"),
                        "move": r.get("move"),
                        "variant": r.get("opponent_variant"),
                        "ko_caveats": _caveat_labels(r),
                    })

    for mrow in info.get("matchup_members") or []:
        if not isinstance(mrow, dict):
            continue
        me = mrow.get("member_run_form") or mrow.get("member")
        for cell in mrow.get("cells") or []:
            if not isinstance(cell, dict):
                continue
            opp = cell.get("opponent")
            variant = cell.get("opponent_variant")
            dd = cell.get("defense_damage")
            worst = dd.get("worst") if isinstance(dd, dict) and dd.get("worst") is not None else cell.get("incoming")
            inc_cavs = _caveat_labels(worst)
            if isinstance(worst, dict) and worst.get("ko_guaranteed") == 1 and worst.get("move"):
                ohkos.append({
                    "opponent": opp,
                    "member": me,
                    "move": worst.get("move"),
                    "variant": variant,
                    "ko_caveats": inc_cavs,
                })
            for side_name, side_dmg in (("offense", cell.get("offense")), ("incoming", worst)):
                if not isinstance(side_dmg, dict):
                    continue
                move_name = str(side_dmg.get("move") or "")
                for label in _caveat_labels(side_dmg):
                    key = (str(opp or ""), str(variant or ""), str(me or ""), f"{side_name}:{move_name}", label)
                    if key not in seen_route_cav:
                        seen_route_cav.add(key)
                        route_caveats.append({
                            "opponent": opp,
                            "variant": variant,
                            "member": me,
                            "side": side_name,
                            "move": move_name or None,
                            "caveat": label,
                        })
    return ohkos, route_caveats


def _collect_canonical_opponents(info: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect sorted canonical opponent + variant identities for input_digest binding."""
    by_opp: dict[str, set[str]] = {}
    for mrow in info.get("matchup_members") or []:
        if not isinstance(mrow, dict):
            continue
        for cell in mrow.get("cells") or []:
            if not isinstance(cell, dict) or not cell.get("opponent"):
                continue
            opp = str(cell["opponent"])
            vid = str(cell.get("opponent_variant") or opp)
            by_opp.setdefault(opp, set()).add(vid)
    cov = info.get("check_coverage")
    if isinstance(cov, dict):
        for row in cov.get("by_opponent") or []:
            if not isinstance(row, dict) or not row.get("opponent"):
                continue
            opp = str(row["opponent"])
            vids = {
                str(v.get("variant_id") or opp)
                for v in (row.get("variants") or [])
                if isinstance(v, dict)
            }
            by_opp.setdefault(opp, set()).update(vids or {opp})
    sel = info.get("selection")
    if isinstance(sel, dict) and isinstance(sel.get("preview_matrix"), dict):
        for opp in sel["preview_matrix"].get("opponents") or []:
            if isinstance(opp, str) and opp:
                by_opp.setdefault(opp, set())
    if isinstance(info.get("ohko_on_us"), dict):
        for opp, rows in info["ohko_on_us"].items():
            vids = {
                str(r.get("opponent_variant") or opp)
                for r in (rows or [])
                if isinstance(r, dict)
            }
            by_opp.setdefault(str(opp), set()).update(vids)
    return [
        {"opponent": opp, "variants": sorted(vids)}
        for opp, vids in sorted(by_opp.items())
    ]


def _role_signals_by_species(roles: dict[str, Any] | None) -> dict[str, list[str]]:
    if not isinstance(roles, dict):
        return {}
    out: dict[str, list[str]] = {}
    for m in roles.get("members") or []:
        if not isinstance(m, dict) or not m.get("species"):
            continue
        sigs = [str(s) for s in (m.get("signals") or []) if isinstance(s, str) and s.strip()]
        out[str(m["species"])] = sigs
    return out


def build_bring_sheet(
    doc: dict[str, Any],
    *,
    candidate_index: int | None = None,
    user_notes: str | None = None,
    team_override: dict[str, Any] | None = None,
    lang: str = "zh",
) -> dict[str, Any]:
    """Build structured Bring Sheet metadata + deterministic Markdown from a canonical skill JSON."""
    info = _unwrap_doc(doc, candidate_index=candidate_index)
    members = _clean_members(info["team"]) if info["team_present"] else []
    roster_complete = bool(members) and all(
        bool(m["moves"] or m["ability"] or m["nature"] or m["spread"]) for m in members
    )
    if team_override is not None:
        if not isinstance(team_override, dict) or not isinstance(team_override.get("pokemon"), list) or not team_override["pokemon"]:
            raise ValueError("team_override must be a team-json object with a non-empty pokemon list")
        if not roster_complete:
            info["team"] = team_override
            info["team_present"] = True
            members = _clean_members(info["team"])
            roster_complete = bool(members) and all(
                bool(m["moves"] or m["ability"] or m["nature"] or m["spread"]) for m in members
            )
    wm, missing_wm = _extract_watermark({"environment": info["raw_env"]})
    roster_status = (
        "complete" if roster_complete
        else ("species_only" if members else "missing_team")
    )
    fmt = info["format"] if info["format"] in ("single", "double") else "single"
    pick_size = 4 if fmt == "double" else 3

    canonical_opponents = _collect_canonical_opponents(info)
    sel = info.get("selection") if isinstance(info.get("selection"), dict) else None
    applied_filters = (
        (sel.get("filter_summary") or {}).get("filters_applied")
        if isinstance(sel, dict) and isinstance(sel.get("filter_summary"), dict)
        else None
    )
    canonical_input = {
        "operator_version": OPERATOR_VERSION,
        "format": fmt,
        "roster_status": roster_status,
        "pokemon": members if members else [{"species": s} for s in info.get("species_hints") or []],
        "opponent_scope": info.get("opponent_scope"),
        "top_k": info.get("top_k"),
        "opponents": canonical_opponents,
        "conditions": info.get("conditions") or {},
        "filters": applied_filters or {},
    }
    def _canon_weight(raw: Any) -> int | float:
        w = round(float(raw if raw is not None else 0.0), 6)
        return int(w) if w.is_integer() else w

    field_plan = info.get("field_plan") if isinstance(info.get("field_plan"), dict) else None
    if field_plan is not None:
        canonical_input["field_pool_teams"] = [
            {
                "id": pt.get("team_id"),
                "label": pt.get("label"),
                "weight": _canon_weight(pt.get("weight")),
                "species": pt.get("species"),
                **({"member_variants": pt.get("member_variants")} if pt.get("member_variants") else {}),
            }
            for pt in (field_plan.get("per_team") or [])
            if isinstance(pt, dict)
        ]
    input_digest = hashlib.sha256(
        json.dumps(canonical_input, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]

    selection_highlights = None
    if field_plan is None and isinstance(sel, dict):
        try:
            import field_pool as _field_pool
            selection_highlights = _field_pool.selection_three_column_summary(sel)
        except Exception:
            selection_highlights = None

    ohkos, route_caveats = _collect_ohko_and_caveats(info)
    ohko_computed = bool(info.get("ohko_computed"))
    zh = lang == "zh"
    ja = lang == "ja"
    t = (lambda z, e, j: z if zh else j if ja else e)

    lines: list[str] = [
        f"# {t('赛前 Bring Sheet', 'Pre-Match Bring Sheet', '試合前 Bring Sheet')} ({fmt.upper()} · {t(f'选出 {pick_size}', f'Pick {pick_size}', f'{pick_size}体選出')})",
        "",
        f"## {t('可复算五元组水印', 'Reproducibility Watermark (5-Tuple)', '再現性ウォーターマーク（5要素）')}",
    ]
    if missing_wm:
        lines.append(
            f"> ⚠️ **{t('身份不完整', 'Incomplete Identity', '識別情報不完全')}**："
            + t(
                f"缺少 {', '.join(missing_wm)}；本单未回填当前环境值，不可称原样复算。",
                f"Missing {', '.join(missing_wm)}; current live values are NOT backfilled and this sheet cannot claim exact recomputation.",
                f"{', '.join(missing_wm)} が欠損しています。現在値で補完していないため同一再計算とは見なせません。",
            )
        )
        lines.append("")

    as_of_txt = (
        json.dumps(wm["as_of"], sort_keys=True, ensure_ascii=False)
        if isinstance(wm["as_of"], dict)
        else (wm["as_of"] or "—")
    )
    fp_txt = json.dumps(wm["source_fingerprints"], sort_keys=True, ensure_ascii=False) if wm["source_fingerprints"] else "—"
    lines.extend([
        f"- **season**: `{wm['season'] or '—'}`",
        f"- **rule**: `{wm['rule'] or '—'}`",
        f"- **asOf**: `{as_of_txt}`",
        f"- **sourceFingerprints**: `{fp_txt}`",
        f"- **calcEngineDigest**: `{wm['calc_engine_digest'] or '—'}`"
        + (f" ({wm['calc_engine_digest_scope']})" if wm["calc_engine_digest_scope"] else ""),
        f"- **inputDigest**: `{input_digest}` · **operator**: `{OPERATOR_VERSION}` · **source**: `{info['source_kind']}`"
        + (f" · **scope**: `{info['opponent_scope']}`" if info.get("opponent_scope") else "")
        + (f" · **topK**: `{info['top_k']}`" if info.get("top_k") else "")
        + (f" · **conditions**: `{json.dumps(info['conditions'], ensure_ascii=False, sort_keys=True)}`" if info.get("conditions") else "")
        + (
            t(
                " · ⚠️ 摘要未包含完整我方配置（可传 `--team` 关联原队 JSON）",
                " · ⚠️ digest excludes full team sets (pass `--team` to bind original team JSON)",
                " · ⚠️ 完全な自パーティ構成を含まない要約（`--team` で元チーム指定可）",
            )
            if roster_status != "complete"
            else ""
        ),
        "",
        f"## {t('登记队伍与 SP 配置', 'Registered Roster & SP Spreads', '登録パーティと SP 配分')}",
    ])
    if members:
        if not roster_complete:
            lines.append(
                f"> ⚠️ {t('当前工件仅含部分或物种级配置，未提供完整队伍配置。', 'Artifact contains partial or species-only sets rather than a complete registered roster.', '一部または種族名のみの構成です。完全な登録パーティではありません。')}"
            )
            lines.append("")
        lines.append(f"| # | {t('宝可梦', 'Pokémon', 'ポケモン')} | {t('道具', 'Item', '持ち物')} | {t('特性', 'Ability', '特性')} | {t('性格', 'Nature', '性格')} | SP | {t('招式', 'Moves', 'わざ')} |")
        lines.append("|---:|---|---|---|---|---|---|")
        for idx, m in enumerate(members, 1):
            lines.append(
                f"| {idx} | **{m['species']}** | {m['item'] or '—'} | {m['ability'] or '—'} | "
                f"{m['nature'] or '—'} | {_format_spread(m['spread'])} | {', '.join(m['moves']) or '—'} |"
            )
    else:
        hint_str = f" ({', '.join(info['species_hints'])})" if info.get("species_hints") else ""
        lines.append(
            f"> ⚠️ {t('来源工件未嵌入完整 `team` 队伍对象，无法还原完整登记配置；请关联原队 JSON。', 'Source artifact does not embed a full `team` object; attach the original team JSON for a complete roster.', '元データに完全な `team` が含まれていないため登録構成を復元できません。元のチーム JSON を参照してください。')}{hint_str}"
        )

    if info.get("speed_order"):
        lines.extend(["", f"## {t('队内速度线', 'Team Speed Lines', 'チーム素早さライン')}"])
        spd_items = [
            f"{r.get('species') or r.get('member')} **{r.get('speed') if r.get('speed') is not None else '?'}**"
            for r in info["speed_order"] if isinstance(r, dict)
        ]
        lines.append("- " + t("常规速度：", "Normal: ", "通常：") + " > ".join(spd_items))
        if info.get("speed_order_tr"):
            tr_items = [
                f"{r.get('species')} **{r.get('speed') if r.get('speed') is not None else '?'}**"
                for r in info["speed_order_tr"] if isinstance(r, dict)
            ]
            lines.append("- " + t("戏法空间：", "Trick Room: ", "トリル：") + " > ".join(tr_items))

    lines.extend(["", f"## {t('确定 OHKO 暴露与伤害边界（ko_caveats）', 'Guaranteed OHKO Exposure & KO Caveats', '確定一発露出とダメージ注記')}"])
    if not ohko_computed and not ohkos and not route_caveats:
        lines.append(
            f"- _{t('当前工件未包含逐格伤害明细，无法判定 OHKO 暴露与伤害边界（非零风险）。', 'This artifact does not include per-cell damage details; OHKO exposure and caveats are uncomputed (not zero risk).', '本データにはセル別のダメージ詳細が含まれないため、確定一発露出と注記は未算出です（リスクゼロではありません）。')}_"
        )
    else:
        if ohkos:
            lines.append(f"- {t(f'共 {len(ohkos)} 条原始格确定 OHKO 标记（需结合下方 ko_caveats 判读）', f'{len(ohkos)} raw guaranteed-OHKO cell route(s) (read with ko_caveats below)', f'確定一発ルート {len(ohkos)} 件（下記の注記と併せて確認）')}:")
            for row in ohkos:
                vtag = f" ({row['variant']})" if row.get("variant") else ""
                ctag = f" [{'; '.join(row['ko_caveats'])}]" if row.get("ko_caveats") else ""
                lines.append(f"  - **{row['opponent']}**{vtag} · `{row['move']}` → **{row['member']}**{ctag}")
        else:
            lines.append(f"- {t('当前电池未发现对手确定 OHKO 路线（已计算，结果为 0）。', 'No guaranteed incoming OHKO routes in this battery (computed: 0).', '本範囲で相手の確定一発ルートは検出されませんでした（算出結果 0）。')}")
        if route_caveats:
            lines.append(f"- **ko_caveats ({len(route_caveats)})**:")
            for rc in route_caveats:
                vtag = f" ({rc['variant']})" if rc.get("variant") else ""
                mtag = f" `{rc['move']}`" if rc.get("move") else ""
                lines.append(f"  - [{rc['side']}] **{rc['opponent']}**{vtag}{mtag} ↔ **{rc['member']}**: {rc['caveat']}")

    cov = info.get("check_coverage")
    duty = info.get("slot_duty")
    role_map = _role_signals_by_species(info.get("roles"))
    if isinstance(cov, dict) or isinstance(duty, dict):
        lines.extend(["", f"## {t('静态 CHECK 覆盖与成员承担（非选出率）', 'Static CHECK Coverage & Member Duty (Not Bring Rate)', '静的 CHECK カバーと担当（選出率ではない）')}"])
        if isinstance(cov, dict):
            dist = cov.get("grade_distribution") or {}
            lines.append(f"- **CHECK**: C2 `{dist.get('C2', 0)}` · C1 `{dist.get('C1', 0)}` · C0 `{dist.get('C0', 0)}`")
            holes = cov.get("holes") or []
            if holes:
                hole_str = ", ".join(
                    f"{h.get('opponent')} ({(h.get('observed_floor') or {}).get('grade') or '?'})"
                    for h in holes if isinstance(h, dict)
                )
                lines.append(f"- **{t('静态缺口（C0/C1）', 'Static Holes (C0/C1)', '静的穴（C0/C1）')} ({len(holes)})**: {hole_str}")
        if isinstance(duty, dict) and isinstance(duty.get("members"), list):
            lines.append("")
            if role_map:
                lines.append(
                    f"| {t('成员', 'Member', 'メンバー')} | {t('队伍职能（roles）', 'Team Roles', '役割（roles）')} | {t('静态 CHECK 承担', 'Static CHECK Duty', '静的 CHECK 担当')} "
                    f"({duty.get('opponents_considered', 0)}/{duty.get('opponents_total', 0)}) |"
                )
                lines.append("|---|---|---|")
            else:
                lines.append(
                    f"| {t('成员', 'Member', 'メンバー')} | {t('静态 CHECK 承担', 'Static CHECK Duty', '静的 CHECK 担当')} "
                    f"({duty.get('opponents_considered', 0)}/{duty.get('opponents_total', 0)}) |"
                )
                lines.append("|---|---|")
            for dm in duty["members"]:
                if not isinstance(dm, dict):
                    continue
                if dm.get("unassigned"):
                    desc = t("静态 CHECK 无承担", "No static CHECK duty", "静的CHECK担当なし")
                else:
                    parts = []
                    if dm.get("essential_count"):
                        parts.append(f"{t('必需', 'Essential', '必須')} {dm['essential_count']} ({', '.join(dm.get('essential_opponents') or [])})")
                    if dm.get("eligible_count"):
                        parts.append(f"{t('可替', 'Replaceable', '代替可')} {dm['eligible_count']} ({', '.join(dm.get('eligible_opponents') or [])})")
                    desc = " · ".join(parts) or "—"
                if role_map:
                    rtxt = ", ".join(role_map.get(str(dm.get("species")), [])) or "—"
                    lines.append(f"| **{dm.get('species')}** | {rtxt} | {desc} |")
                else:
                    lines.append(f"| **{dm.get('species')}** | {desc} |")
            if not role_map:
                lines.append(
                    f"\n_{t('说明：本工件未附 roles 职能表；静态 CHECK 承担仅反映 1v1 应对，非选出率或辅助价值评分。', 'Note: roles table not present in this artifact; static CHECK duty reflects 1v1 checks only, never bring rate or support value.', '注：本データには役割表が含まれません。静的 CHECK 担当は 1対1 の対応のみを示し、選出率や補助価値ではありません。')}_"
                )

    if isinstance(sel, dict):
        lines.extend(["", f"## {t('合法选出事实（中性排序，不指定首发）', 'Legal Selection Facts (Neutral Order, No Lead Claim)', '合法選出事実（中立順・先発指定なし）')}"])
        combos = sel.get("combos") if isinstance(sel.get("combos"), list) else []
        enum_count = sel.get("combos_count") if isinstance(sel.get("combos_count"), int) else len(combos)
        if isinstance(sel.get("legal_combos_count"), int):
            legal_count = sel["legal_combos_count"]
        elif combos:
            legal_count = sum(1 for c in combos if isinstance(c, dict) and c.get("legal_pick_complete", True))
        else:
            legal_count = 0 if sel.get("legal_pick_complete") is False else enum_count
        if sel.get("legal_pick_complete") is False or legal_count != enum_count:
            lines.append(
                f"- {t('合法完整组合数', 'Legal complete lineups', '合法完全選出数')}: `{legal_count}` "
                f"({t('枚举组数', 'enumerated', '列挙数')}: `{enum_count}`)"
            )
        else:
            lines.append(f"- {t('合法组合数', 'Legal pick subsets', '合法選出数')}: `{legal_count}`")
        fs = sel.get("filter_summary")
        if isinstance(fs, dict):
            lines.append(
                f"- {t('筛选条件', 'Filters applied', '適用フィルタ')}: `{json.dumps(fs.get('filters_applied') or {}, ensure_ascii=False, sort_keys=True)}`"
            )
            lines.append(f"- {t('筛选命中', 'Filter matches', 'フィルタ一致')}: `{fs.get('matched_combos', 0)}/{fs.get('total_combos', enum_count)}`")
            if fs.get("empty"):
                lines.append(f"  - _{t('无满足当前全部筛选条件的合法组合。', 'No legal lineup matched all active filters.', 'すべてのフィルタ条件を満たす合法選出はありません。')}_")
        routes = sel.get("mega_routes") or []
        if routes:
            rt = ", ".join(f"{r.get('form')} ({r.get('lineup_count')})" for r in routes if isinstance(r, dict))
            lines.append(f"- **Mega Routes**: {rt}")
        pm = sel.get("preview_matrix")
        if isinstance(pm, dict):
            lines.append(
                f"- {t('对手预览模式', 'Opponent preview mode', '相手プレビュー形式')}: `{pm.get('opponent_mode')}` "
                f"({', '.join(pm.get('opponents') or [])})"
            )

    def _fmt_combo_col(col: dict[str, Any] | None) -> str:
        if not isinstance(col, dict) or not col.get("members"):
            return "—"
        mems = " / ".join(str(x) for x in col["members"])
        return f"{mems} (C2 {col.get('c2', 0)} · C1 {col.get('c1', 0)} · C0 {col.get('c0', 0)})"

    def _fmt_zero_c0(z: dict[str, Any] | None) -> str:
        if not isinstance(z, dict):
            return "—"
        if not z.get("available"):
            return t(
                f"无 0-C0 组合（最少 C0={z.get('min_c0_observed', '?')}）",
                f"None (min C0={z.get('min_c0_observed', '?')})",
                f"0-C0 なし（最小 C0={z.get('min_c0_observed', '?')}）",
            )
        if z.get("same_as_broadest"):
            return t("同最广覆盖", "Same as broadest", "最大カバーと同一")
        return _fmt_combo_col(z)

    def _fmt_counter_switch(cs: dict[str, Any] | None) -> str:
        if not isinstance(cs, dict) or not cs.get("needed"):
            return t("无需变阵（全员覆盖）", "No switch needed", "変更不要")
        trig = cs.get("trigger_opponent") or "?"
        if not cs.get("available"):
            return t(
                f"缺口 {trig} ({cs.get('baseline_grade')}) 无更高静态覆盖替代",
                f"Hole {trig} ({cs.get('baseline_grade')}): no higher static alt",
                f"穴 {trig} ({cs.get('baseline_grade')})：上位代替なし",
            )
        mems = " / ".join(str(x) for x in (cs.get("members") or []))
        return (
            f"{t('若针对', 'If targeting', '対策時')} **{trig}** "
            f"({cs.get('baseline_grade')}→{cs.get('switch_grade')}): {mems}"
        )

    if isinstance(field_plan, dict) and field_plan.get("grouped_by_lineup"):
        fp_team_count = field_plan.get("team_count", 0)
        fp_group_count = len(field_plan.get("grouped_by_lineup") or [])
        lines.extend([
            "",
            f"## {t('对手池按选出分组对照表（三列中性事实）', 'Grouped Field-Pool Matchup Plan (Neutral 3-Column Facts)', '相手プール選出グループ別対照表（中立3列事実）')}",
            f"- **{t('对手池', 'Bucket', 'プール')}**: `{field_plan.get('bucket_name') or '—'}` "
            f"({t(f'共 {fp_team_count} 支构筑，按最广覆盖选出合并为 {fp_group_count} 组', f'{fp_team_count} teams grouped into {fp_group_count} base lineups', f'{fp_team_count}構築を{fp_group_count}選出グループに統合')})",
            "",
        ])
        for g_idx, grp in enumerate(field_plan.get("grouped_by_lineup") or [], 1):
            if not isinstance(grp, dict):
                continue
            lm = " / ".join(str(x) for x in (grp.get("lineup_members") or []))
            share_pct = round(float(grp.get("weight_share_sum") or 0.0) * 100, 1)
            lines.append(
                f"### {t(f'选出组 {g_idx}', f'Lineup Group {g_idx}', f'選出グループ {g_idx}')}: **{lm}** "
                f"({grp.get('team_count', 0)} {t('队', 'teams', '構築')} · {share_pct}%)"
            )
            lines.append(
                f"| {t('对手构筑', 'Opponent Team', '相手構築')} | {t('权重占比', 'Weight', '重み')} | "
                f"{t('最广覆盖（最少 C0 / 最多 C2）', 'Broadest Coverage', '最大カバー')} | "
                f"{t('无 C0 兜底', 'Zero-C0 Floor', '0-C0 保険')} | "
                f"{t('针对变阵（触发条件）', 'Counter-Switch (Trigger)', '対策スイッチ（条件）')} |"
            )
            lines.append("|---|---:|---|---|---|")
            for tm in grp.get("teams") or []:
                if not isinstance(tm, dict):
                    continue
                w_pct = f"{round(float(tm.get('weight_share') or 0.0) * 100, 1)}% (x{tm.get('weight', 1)})"
                lines.append(
                    f"| **{tm.get('label')}** | {w_pct} | "
                    f"{_fmt_combo_col(tm.get('broadest_coverage'))} | "
                    f"{_fmt_zero_c0(tm.get('zero_c0_floor'))} | "
                    f"{_fmt_counter_switch(tm.get('counter_switch'))} |"
                )
            lines.append("")
        lines.append(
            f"_{t('说明：三列均由静态 1v1 CHECK 覆盖计数派生，按字典序中性打破平局；不输出推荐首发或胜率。', 'Note: All three columns derive from static 1v1 CHECK coverage counts with neutral tie-breaking; never lead order or win rates.', '注：3列とも静的1対1 CHECKカバー数から算出し、推奨先発や勝率は出しません。')}_"
        )
    elif isinstance(selection_highlights, dict):
        lines.extend([
            "",
            f"## {t('选出三列中性摘要（基于当前电池静态 CHECK）', 'Neutral 3-Column Selection Facts (Static CHECK)', '中立3列選出サマリー（静的 CHECK）')}",
            f"- **{t('最广覆盖', 'Broadest Coverage', '最大カバー')}**: {_fmt_combo_col(selection_highlights.get('broadest_coverage'))}",
            f"- **{t('无 C0 兜底', 'Zero-C0 Floor', '0-C0 保険')}**: {_fmt_zero_c0(selection_highlights.get('zero_c0_floor'))}",
            f"- **{t('针对变阵', 'Counter-Switch', '対策スイッチ')}**: {_fmt_counter_switch(selection_highlights.get('counter_switch'))}",
        ])

    lines.extend([
        "",
        f"## {t('用户临场笔记（手填，非确定性算子结论）', 'User Notes (Hand-Authored, Non-Authoritative)', 'ユーザーメモ（手入力・非公式）')}",
        user_notes.strip() if isinstance(user_notes, str) and user_notes.strip()
        else f"_{t('（此处可记录首发/后排计划与临场应对笔记；确定性工具不生成推荐首发。）', '(Record your own lead/backline notes here; deterministic operators never fabricate recommended leads.)', '（先発・裏選出のメモ欄。確定的ツールは推奨先発を生成しません。）')}_",
    ])
    if info.get("ai_notes"):
        lines.extend([
            "",
            f"## {t('AI 辅助说明（非权威散文，以确定性事实为准）', 'AI Commentary (Non-Authoritative Prose)', 'AI解説（非権威テキスト・確定事実優先）')}",
            *info["ai_notes"],
        ])

    out_doc = {
        "kind": "bring_sheet",
        "operator_version": OPERATOR_VERSION,
        "source_kind": info["source_kind"],
        "format": fmt,
        "pick_size": pick_size,
        "roster_status": roster_status,
        "ohko_computed": ohko_computed,
        "ohko_count": len(ohkos),
        "ko_caveats_count": len(route_caveats),
        "watermark": wm,
        "incomplete_identity": bool(missing_wm),
        "missing_identity_fields": missing_wm,
        "input_digest": input_digest,
        "canonical_input": canonical_input,
        "markdown": "\n".join(lines).rstrip() + "\n",
    }
    if field_plan is not None:
        out_doc["field_plan"] = field_plan
    if selection_highlights is not None:
        out_doc["selection_highlights"] = selection_highlights
    return out_doc
