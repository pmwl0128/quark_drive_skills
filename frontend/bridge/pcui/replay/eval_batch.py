"""In-repo batch replay quality & performance evaluator (`python -m pcui replay eval`).

Replaces ad-hoc `.cache` audit scripts with a single authoritative, schema-accurate evaluator
computing the fixed Phase 1a/1b metric set defined in `frontend/replay-v2-design.md` §8:
  - Protocol & enum pass rate (strict Python check + optional Node Zod schema cross-check)
  - Event attribution quality (unknown-source damage/heal, weather damage, unparsed captions)
  - Inference correctness (conflict games, impossible damage rate, unsupported breakdown)
  - Showdown full-turn verifier stats (checked, eliminated, all-fail rate & reasons)
  - Per-turn warnings & read-only GlobalStateAuditor integrity stats (clean/healed/tainted + finding codes)
  - Retrospective false exclusions (hard exclusions vs likelihood-zero before explicit reveal)
  - Mine-side known-config entry-ability channel recall (overall + Intimidate)
  - `step_turn` latency percentiles split by format (`all`, `single`, `double`)
"""
from __future__ import annotations

import json
import math
import subprocess
import time
from collections import Counter
from copy import deepcopy
from pathlib import Path
from typing import Any

from .dex_runtime import DexRuntime, get_dex_runtime
from .mechanics import DexMechanics, get_dex_mechanics
from .ncp_pool import NcpEnginePool, get_ncp_pool
from .session import ReplaySession
from .state import (
    ReplayInputError,
    _VALID_DMG_SOURCES,
    _VALID_EVENT_TYPES,
    _VALID_HEAL_SOURCES,
    _VALID_SWITCH_REASONS,
)
from .team_index import ReplayIndexManager, get_index_manager


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    xs = sorted(values)
    k = (len(xs) - 1) * (pct / 100.0)
    lo = int(math.floor(k))
    hi = int(math.ceil(k))
    if lo == hi:
        return round(xs[lo], 1)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo), 1)


def _latency_stats(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "p50Ms": 0.0, "p90Ms": 0.0, "p95Ms": 0.0, "maxMs": 0.0, "meanMs": 0.0}
    return {
        "count": len(values),
        "p50Ms": _percentile(values, 50.0),
        "p90Ms": _percentile(values, 90.0),
        "p95Ms": _percentile(values, 95.0),
        "maxMs": round(max(values), 1),
        "meanMs": round(sum(values) / len(values), 1),
    }


def _scan_snapshot_events(snap: dict[str, Any]) -> dict[str, Any]:
    """Static scan of event counts, unknown sources, and illegal enum values before replay."""
    illegal: Counter[str] = Counter()
    dmg_by_kind: Counter[str] = Counter()
    heal_by_kind: Counter[str] = Counter()
    event_types: Counter[str] = Counter()
    turns_count = 0
    for t_rec in snap.get("turns") or []:
        turns_count += 1
        for ev in t_rec.get("events") or []:
            etype = str(ev.get("type") or "")
            event_types[etype] += 1
            if etype not in _VALID_EVENT_TYPES:
                illegal[f"event.type:{etype}"] += 1
                continue
            if etype == "damage":
                sk = str(ev.get("sourceKind", "unknown"))
                dmg_by_kind[sk] += 1
                if sk not in _VALID_DMG_SOURCES:
                    illegal[f"damage.sourceKind:{sk}"] += 1
            elif etype == "heal":
                sk = str(ev.get("sourceKind", "unknown"))
                heal_by_kind[sk] += 1
                if sk not in _VALID_HEAL_SOURCES:
                    illegal[f"heal.sourceKind:{sk}"] += 1
            elif etype == "switch":
                reason = str(ev.get("reason", "voluntary"))
                if reason not in _VALID_SWITCH_REASONS:
                    illegal[f"switch.reason:{reason}"] += 1
    return {
        "turns": turns_count,
        "illegal": illegal,
        "dmg_by_kind": dmg_by_kind,
        "heal_by_kind": heal_by_kind,
        "event_types": event_types,
    }


def _coerce_legacy_enums(snap: dict[str, Any]) -> dict[str, Any]:
    """Optional legacy coercion ONLY when `--lenient-legacy` is explicitly passed for pre-1a baselines."""
    out = deepcopy(snap)
    for t_rec in out.get("turns") or []:
        for ev in t_rec.get("events") or []:
            if ev.get("type") == "heal" and ev.get("sourceKind") == "field":
                ev["sourceKind"] = "terrain"
            elif ev.get("type") == "switch" and ev.get("reason") == "drag_in":
                ev["reason"] = "forced"
            elif ev.get("type") == "damage" and ev.get("sourceKind") == "contact":
                ev["sourceKind"] = "other"
    return out


def _run_zod_batch_check(files: list[Path], repo_root: Path) -> dict[str, Any] | None:
    """Validate snapshot files directly against `frontend/protocol/src/replay.ts` via Node if available."""
    replay_ts = repo_root / "frontend" / "protocol" / "src" / "replay.ts"
    if not replay_ts.is_file() or not files:
        return None
    script = (
        "import fs from 'node:fs';"
        "import { ReplayPortableSnapshotDtoSchema } from './frontend/protocol/src/replay.ts';"
        "const paths = JSON.parse(fs.readFileSync(0, 'utf8'));"
        "let pass = 0, fail = 0;"
        "const failedFiles = [];"
        "const issues = {};"
        "for (const p of paths) {"
        "  const d = JSON.parse(fs.readFileSync(p, 'utf8'));"
        "  const r = ReplayPortableSnapshotDtoSchema.safeParse(d);"
        "  if (r.success) { pass++; } else {"
        "    fail++; failedFiles.push(p);"
        "    for (const i of r.error.issues) {"
        "      const k = i.code + ' | ' + i.path.filter(x => typeof x === 'string').join('.') + ' | ' + i.message;"
        "      issues[k] = (issues[k] || 0) + 1;"
        "    }"
        "  }"
        "}"
        "console.log(JSON.stringify({ total: paths.length, pass, fail, issues, failedFiles: failedFiles.slice(0, 20) }));"
    )
    try:
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            input=json.dumps([str(p) for p in files]),
            text=True,
            capture_output=True,
            cwd=str(repo_root),
            timeout=120,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        return None
    return None


def _measure_mine_entry_recall(
    snap: dict[str, Any],
    *,
    dex: DexRuntime,
    mechanics: DexMechanics,
) -> tuple[int, int, int, int]:
    """Return `(opportunities, detected, intimidate_opp, intimidate_det)` on known mine team."""
    mine_abs: dict[str, str] = {}
    for m in (snap.get("start") or {}).get("mineTeam") or []:
        sp = dex.resolve_canonical("pokemon", str(m.get("species") or ""), fuzzy=True) or str(m.get("species") or "")
        ab = dex.resolve_canonical("ability", str(m.get("ability") or ""), fuzzy=True) or str(m.get("ability") or "")
        if sp and ab:
            mine_abs[sp] = ab
            mine_abs[dex.base_species_of(sp)] = ab

    always_entry = {
        ab for ab, meta in mechanics.entry_abilities.items()
        if meta.get("alwaysAnnounces", True)
    }

    opp = det = intim_opp = intim_det = 0
    cur_weather = ""
    cur_terrain = ""
    for t_rec in snap.get("turns") or []:
        evs = t_rec.get("events") or []
        mine_triggered = {
            (ev.get("slot"), dex.resolve_canonical("ability", str(ev.get("ability") or ""), fuzzy=True) or str(ev.get("ability") or ""))
            for ev in evs
            if ev.get("type") == "ability_trigger" and ev.get("side") == "mine"
        }
        seen_turn_entries: set[tuple[str, str]] = set()
        for ev in evs:
            et = ev.get("type")
            if et == "weather":
                cur_weather = "" if ev.get("action") == "end" else str(ev.get("weather") or "")
            elif et == "terrain":
                cur_terrain = "" if ev.get("action") == "end" else str(ev.get("terrain") or "")
            elif et == "ability_trigger":
                ab_t = dex.resolve_canonical("ability", str(ev.get("ability") or ""), fuzzy=True) or str(ev.get("ability") or "")
                if ab_t in mechanics.weather_abilities:
                    cur_weather = mechanics.weather_abilities[ab_t]
                if ab_t in mechanics.terrain_abilities:
                    cur_terrain = mechanics.terrain_abilities[ab_t]
            elif et == "switch" and ev.get("side") == "mine":
                slot = str(ev.get("slot") or "")
                sp = dex.resolve_canonical("pokemon", str(ev.get("species") or ""), fuzzy=True) or str(ev.get("species") or "")
                ab = mine_abs.get(sp) or mine_abs.get(dex.base_species_of(sp))
                if not ab or ab not in always_entry:
                    continue
                # Weather/Terrain abilities do not re-announce when the same weather/terrain is already active.
                if ab in mechanics.weather_abilities and cur_weather == mechanics.weather_abilities[ab]:
                    continue
                if ab in mechanics.terrain_abilities and cur_terrain == mechanics.terrain_abilities[ab]:
                    continue
                key = (slot, sp)
                if key in seen_turn_entries:
                    continue
                seen_turn_entries.add(key)
                opp += 1
                hit = (slot, ab) in mine_triggered
                if hit:
                    det += 1
                if ab == "Intimidate":
                    intim_opp += 1
                    if hit:
                        intim_det += 1
    return opp, det, intim_opp, intim_det


def evaluate_snapshot_batch(
    snapshot_paths: list[Path],
    *,
    check_zod: bool = True,
    lenient_legacy: bool = False,
    dex: DexRuntime | None = None,
    ncp: NcpEnginePool | None = None,
    index_mgr: ReplayIndexManager | None = None,
    mechanics: DexMechanics | None = None,
    verbose_progress: bool = False,
) -> dict[str, Any]:
    """Evaluate a list of portable replay snapshot JSON files and return full fixed metrics."""
    dex = dex or get_dex_runtime()
    ncp = ncp or get_ncp_pool()
    index_mgr = index_mgr or get_index_manager()
    mechanics = mechanics or get_dex_mechanics()

    repo_root = Path(__file__).resolve().parents[4]
    zod_summary = _run_zod_batch_check(snapshot_paths, repo_root) if check_zod else None

    total = len(snapshot_paths)
    replayed_ok = 0
    replayed_errors: list[dict[str, str]] = []
    format_counts: Counter[str] = Counter()
    total_turns = 0

    # Static event & protocol aggregates
    static_protocol_pass = 0
    illegal_enums: Counter[str] = Counter()
    dmg_by_kind: Counter[str] = Counter()
    heal_by_kind: Counter[str] = Counter()
    unparsed_total = 0
    unparsed_texts: Counter[str] = Counter()

    # Inference aggregates
    conflict_games = 0
    conflict_members = 0
    conflict_game_names: list[str] = []
    dmg_total = 0
    dmg_accepted = 0
    dmg_impossible = 0
    dmg_unsupported = 0
    dmg_unsupported_reasons: Counter[str] = Counter()
    speed_obs_total = 0
    hp_clues_total = 0
    hp_clues_by_kind: Counter[str] = Counter()

    # Showdown verifier aggregates (per active foe x verified turn)
    sd_checks_total = 0
    sd_candidates_total = 0
    sd_eliminated_total = 0
    sd_all_fail_checks = 0
    sd_all_fail_games = 0
    sd_fail_reasons: Counter[str] = Counter()

    # Warnings & GlobalStateAuditor integrity aggregates
    turn_warnings_total = 0
    games_with_warnings = 0
    integrity_turn_status: Counter[str] = Counter()
    integrity_finding_codes: Counter[str] = Counter()
    games_tainted = 0
    games_sticky_tainted = 0
    tainted_obs_skipped_total = 0
    tainted_obs_admitted_total = 0

    # Retrospective false exclusions
    reveals_total = 0
    hard_false_exclusions: list[dict[str, Any]] = []
    zero_lik_false_exclusions: list[dict[str, Any]] = []

    # Mine-side channel recall
    mine_entry_opp = 0
    mine_entry_det = 0
    mine_intim_opp = 0
    mine_intim_det = 0

    # Latency (ms)
    step_ms_all: list[float] = []
    step_ms_single: list[float] = []
    step_ms_double: list[float] = []

    t_batch_start = time.monotonic()

    for idx_f, path in enumerate(snapshot_paths, 1):
        snap = json.loads(path.read_text(encoding="utf-8"))
        fmt = str((snap.get("start") or {}).get("format") or "double")
        format_counts[fmt] += 1

        scan = _scan_snapshot_events(snap)
        total_turns += scan["turns"]
        illegal_enums.update(scan["illegal"])
        dmg_by_kind.update(scan["dmg_by_kind"])
        heal_by_kind.update(scan["heal_by_kind"])
        if not scan["illegal"]:
            static_protocol_pass += 1

        # Sibling diag unparsed captions if present
        diag_path = path.with_name(path.name.replace("_snapshot.json", "_diag.json"))
        if diag_path != path and diag_path.is_file():
            try:
                diag_doc = json.loads(diag_path.read_text(encoding="utf-8"))
                for um in diag_doc.get("unparsedMessages") or []:
                    unparsed_total += 1
                    txt = str(um.get("text") or "").strip()
                    if txt:
                        unparsed_texts[txt] += 1
            except Exception:
                pass

        # Mine-side known-config recall
        m_opp, m_det, i_opp, i_det = _measure_mine_entry_recall(snap, dex=dex, mechanics=mechanics)
        mine_entry_opp += m_opp
        mine_entry_det += m_det
        mine_intim_opp += i_opp
        mine_intim_det += i_det

        replay_snap = _coerce_legacy_enums(snap) if (lenient_legacy and scan["illegal"]) else snap
        try:
            sess = ReplaySession(
                start_request=replay_snap["start"],
                dex=dex,
                ncp=ncp,
                index_mgr=index_mgr,
            )
            game_has_all_fail = False
            game_has_warn = False
            game_has_tainted = False
            game_has_sticky = False

            for t_rec in replay_snap.get("turns") or []:
                turn_num = int(t_rec["turn"])
                # Capture pre-turn exclusions & feasible sets for retrospective false-exclusion check
                pre_hard_items = {m.index: set(m.excluded_items) for m in sess.state.foe_team}
                pre_hard_abs = {m.index: set(m.excluded_abilities) for m in sess.state.foe_team}
                pre_item_feas = {
                    f_idx: {r["name"]: bool(r.get("feasible", True)) for r in inf.item_shares if r.get("name")}
                    for f_idx, inf in sess.inferences.items()
                }
                pre_ab_feas = {
                    f_idx: {r["name"]: bool(r.get("feasible", True)) for r in inf.ability_shares if r.get("name")}
                    for f_idx, inf in sess.inferences.items()
                }

                body: dict[str, Any] = {
                    "expectedRevision": sess.revision,
                    "turn": turn_num,
                    **({"events": t_rec["events"]} if "events" in t_rec else {}),
                    **({"protocolLines": t_rec["protocolLines"]} if "protocolLines" in t_rec else {}),
                    **({"endOfTurnHud": t_rec["endOfTurnHud"]} if "endOfTurnHud" in t_rec else {}),
                    **({"integrity": t_rec["integrity"]} if "integrity" in t_rec else {}),
                }
                t0 = time.monotonic()
                resp = sess.step_turn(body)
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                step_ms_all.append(elapsed_ms)
                if fmt == "single":
                    step_ms_single.append(elapsed_ms)
                else:
                    step_ms_double.append(elapsed_ms)

                # Warnings
                twarns = resp.get("warnings") or []
                if twarns:
                    turn_warnings_total += len(twarns)
                    game_has_warn = True

                # Read-only GlobalStateAuditor integrity
                integ = resp.get("integrity") or {}
                ist = str(integ.get("status") or "clean")
                integrity_turn_status[ist] += 1
                if ist == "tainted":
                    game_has_tainted = True
                for fd in integ.get("findings") or []:
                    integrity_finding_codes[str(fd.get("code") or "unknown")] += 1
                    if fd.get("sticky"):
                        game_has_sticky = True

                # Retrospective false exclusions on newly revealed items/abilities this turn
                delta = resp.get("turnDelta") or {}
                for rev in delta.get("revealedItems") or []:
                    reveals_total += 1
                    fi = int(rev["foeIndex"])
                    it_name = str(rev["item"])
                    if it_name in pre_hard_items.get(fi, set()):
                        hard_false_exclusions.append({
                            "file": path.name, "turn": turn_num, "kind": "item",
                            "species": rev.get("species"), "value": it_name,
                        })
                    elif it_name in pre_item_feas.get(fi, {}) and not pre_item_feas[fi][it_name]:
                        zero_lik_false_exclusions.append({
                            "file": path.name, "turn": turn_num, "kind": "item",
                            "species": rev.get("species"), "value": it_name,
                        })
                for rev in delta.get("revealedAbilities") or []:
                    reveals_total += 1
                    fi = int(rev["foeIndex"])
                    ab_name = str(rev["ability"])
                    if ab_name in pre_hard_abs.get(fi, set()):
                        hard_false_exclusions.append({
                            "file": path.name, "turn": turn_num, "kind": "ability",
                            "species": rev.get("species"), "value": ab_name,
                        })
                    elif ab_name in pre_ab_feas.get(fi, {}) and not pre_ab_feas[fi][ab_name]:
                        zero_lik_false_exclusions.append({
                            "file": path.name, "turn": turn_num, "kind": "ability",
                            "species": rev.get("species"), "value": ab_name,
                        })

                # Showdown verifier stats for checks executed on THIS turn
                for fa in resp.get("foeAnalysis") or []:
                    sv = fa.get("showdownVerification")
                    if isinstance(sv, dict) and sv.get("turn") == turn_num and int(sv.get("checked") or 0) > 0:
                        checked = int(sv["checked"])
                        consistent = int(sv.get("consistent") or 0)
                        elims = sv.get("eliminated") or []
                        sd_checks_total += 1
                        sd_candidates_total += checked
                        sd_eliminated_total += len(elims)
                        if consistent == 0:
                            sd_all_fail_checks += 1
                            game_has_all_fail = True
                            for el in elims:
                                for rsn in el.get("reasons") or []:
                                    tag = str(rsn).split(":")[0][:80]
                                    sd_fail_reasons[tag] += 1

            # Final battle state inference counts + independent Phase 1b Gate #1 audit
            tainted_slots_by_turn: dict[int, set[str]] = {}
            tainted_evidx_by_turn: dict[int, set[int]] = {}
            _non_iso = {"condition_timer_mismatch", "audit_auto_expired", "condition_end_without_start", "condition_end_mismatch"}
            for ti in sess.turn_integrities:
                tn = int(ti["turn"])
                for fd in ti.get("findings") or []:
                    if fd.get("slots"):
                        tainted_slots_by_turn.setdefault(tn, set()).update(fd["slots"])
                    elif fd.get("code") not in _non_iso:
                        tainted_slots_by_turn.setdefault(tn, set()).update({"mine_a", "mine_b", "foe_a", "foe_b"})
                    if fd.get("eventIndex") is not None and fd.get("code") not in _non_iso:
                        tainted_evidx_by_turn.setdefault(tn, set()).add(int(fd["eventIndex"]))
            tainted_obs_skipped_total += len(sess.skipped_tainted_obs)

            game_conflict = False
            for foe in sess.state.foe_team:
                inf = sess.inferences[foe.index]
                if inf.state == "conflict":
                    game_conflict = True
                    conflict_members += 1
                dmg_accepted += len(inf.damage_accepted)
                dmg_impossible += len(inf.damage_impossible)
                dmg_unsupported += len(inf.damage_unsupported)
                dmg_total += len(inf.damage_accepted) + len(inf.damage_impossible) + len(inf.damage_unsupported)
                for u in inf.damage_unsupported:
                    dmg_unsupported_reasons[str(u.get("reason") or "other")] += 1
                for dob in sess.damage_by_foe[foe.index]:
                    if dob.was_sticky_tainted or dob.event_index in tainted_evidx_by_turn.get(dob.turn, set()) or any(s in tainted_slots_by_turn.get(dob.turn, set()) for s in dob.slots):
                        tainted_obs_admitted_total += 1
                speed_obs_total += len(sess.speed_by_foe[foe.index])
                for sob in sess.speed_by_foe[foe.index]:
                    if sob.was_sticky_tainted or sob.event_index in tainted_evidx_by_turn.get(sob.turn, set()) or any(s in tainted_slots_by_turn.get(sob.turn, set()) for s in sob.slots):
                        tainted_obs_admitted_total += 1
                for hc in sess.hp_clues_by_foe[foe.index]:
                    hp_clues_total += 1
                    hp_clues_by_kind[hc.clue_kind] += 1
                    if hc.was_sticky_tainted or hc.event_index in tainted_evidx_by_turn.get(hc.turn, set()) or any(s in tainted_slots_by_turn.get(hc.turn, set()) for s in hc.slots):
                        tainted_obs_admitted_total += 1

            if game_conflict:
                conflict_games += 1
                conflict_game_names.append(path.name)
            if game_has_all_fail:
                sd_all_fail_games += 1
            if game_has_warn:
                games_with_warnings += 1
            if game_has_tainted:
                games_tainted += 1
            if game_has_sticky:
                games_sticky_tainted += 1
            replayed_ok += 1
        except (ReplayInputError, Exception) as exc:
            replayed_errors.append({"file": path.name, "error": f"{type(exc).__name__}: {exc}"})

        if verbose_progress and (idx_f % 20 == 0 or idx_f == total):
            print(
                f"[eval] {idx_f}/{total} ok={replayed_ok} err={len(replayed_errors)} "
                f"conflicts={conflict_games} elapsed={time.monotonic() - t_batch_start:.1f}s",
                flush=True,
            )

    unk_dmg = int(dmg_by_kind.get("unknown", 0))
    unk_heal = int(heal_by_kind.get("unknown", 0))

    return {
        "schema": "quark_drive_replay_eval.v1",
        "elapsedSec": round(time.monotonic() - t_batch_start, 2),
        "overview": {
            "totalSnapshots": total,
            "replayedOk": replayed_ok,
            "replayedErrorsCount": len(replayed_errors),
            "replayedErrors": replayed_errors[:30],
            "formatCounts": dict(format_counts),
            "totalTurns": total_turns,
        },
        "protocol": {
            "staticEnumPassCount": static_protocol_pass,
            "staticEnumPassRate": round(static_protocol_pass / max(1, total), 4),
            "illegalEnumTotal": sum(illegal_enums.values()),
            "illegalEnums": dict(illegal_enums.most_common()),
            "zod": zod_summary,
        },
        "attribution": {
            "damageTotal": sum(dmg_by_kind.values()),
            "damageBySourceKind": dict(dmg_by_kind.most_common()),
            "unknownDamage": unk_dmg,
            "weatherDamage": int(dmg_by_kind.get("weather", 0)),
            "healTotal": sum(heal_by_kind.values()),
            "healBySourceKind": dict(heal_by_kind.most_common()),
            "unknownHeal": unk_heal,
            "unknownHpCombined": unk_dmg + unk_heal,
            "unparsedCaptionsTotal": unparsed_total,
            "unparsedCaptionsTop": unparsed_texts.most_common(20),
        },
        "inference": {
            "conflictGames": conflict_games,
            "conflictGamesRate": round(conflict_games / max(1, replayed_ok), 4),
            "conflictMembers": conflict_members,
            "conflictGameFiles": conflict_game_names,
            "damageObsTotal": dmg_total,
            "damageObsAccepted": dmg_accepted,
            "damageObsImpossible": dmg_impossible,
            "damageObsImpossibleRate": round(dmg_impossible / max(1, dmg_total), 4),
            "damageObsUnsupported": dmg_unsupported,
            "damageObsUnsupportedReasons": dict(dmg_unsupported_reasons.most_common()),
            "speedObsTotal": speed_obs_total,
            "hpCluesTotal": hp_clues_total,
            "hpCluesByKind": dict(hp_clues_by_kind.most_common()),
        },
        "showdownVerifier": {
            "checksTotal": sd_checks_total,
            "candidatesTotal": sd_candidates_total,
            "eliminatedTotal": sd_eliminated_total,
            "eliminatedRate": round(sd_eliminated_total / max(1, sd_candidates_total), 4),
            "allFailChecks": sd_all_fail_checks,
            "allFailRate": round(sd_all_fail_checks / max(1, sd_checks_total), 4),
            "allFailGames": sd_all_fail_games,
            "topAllFailReasons": sd_fail_reasons.most_common(15),
        },
        "warningsAndIntegrity": {
            "perTurnWarningsTotal": turn_warnings_total,
            "gamesWithWarnings": games_with_warnings,
            "integrityTurnStatus": dict(integrity_turn_status),
            "gamesWithTaintedTurn": games_tainted,
            "gamesWithStickyTaintedTurn": games_sticky_tainted,
            "taintedObservationsSkipped": tainted_obs_skipped_total,
            "taintedObservationsAdmitted": tainted_obs_admitted_total,
            "findingCodeCounts": dict(integrity_finding_codes.most_common()),
        },
        "retrospectiveFalseExclusions": {
            "revealsTotal": reveals_total,
            "hardFalseExclusionsCount": len(hard_false_exclusions),
            "hardFalseExclusions": hard_false_exclusions[:30],
            "zeroLikelihoodFalseExclusionsCount": len(zero_lik_false_exclusions),
            "zeroLikelihoodFalseExclusions": zero_lik_false_exclusions[:30],
        },
        "mineChannelRecall": {
            "entryAbilitiesOpportunities": mine_entry_opp,
            "entryAbilitiesDetected": mine_entry_det,
            "entryAbilitiesRecall": round(mine_entry_det / max(1, mine_entry_opp), 4),
            "intimidateOpportunities": mine_intim_opp,
            "intimidateDetected": mine_intim_det,
            "intimidateRecall": round(mine_intim_det / max(1, mine_intim_opp), 4),
        },
        "latency": {
            "all": _latency_stats(step_ms_all),
            "single": _latency_stats(step_ms_single),
            "double": _latency_stats(step_ms_double),
        },
    }


def format_eval_summary(report: dict[str, Any]) -> str:
    ov = report["overview"]
    pr = report["protocol"]
    at = report["attribution"]
    inf = report["inference"]
    sv = report["showdownVerifier"]
    wi = report["warningsAndIntegrity"]
    rf = report["retrospectiveFalseExclusions"]
    mc = report["mineChannelRecall"]
    lt = report["latency"]
    zod_str = (
        f"{pr['zod']['pass']}/{pr['zod']['total']}"
        if isinstance(pr.get("zod"), dict)
        else "skipped"
    )
    lines = [
        f"=== Replay Batch Eval ({ov['totalSnapshots']} snapshots, {ov['totalTurns']} turns, {report['elapsedSec']}s) ===",
        f"  Replayed OK: {ov['replayedOk']}/{ov['totalSnapshots']} (errors={ov['replayedErrorsCount']}) | formats={ov['formatCounts']}",
        f"  Protocol:    static={pr['staticEnumPassCount']}/{ov['totalSnapshots']} (illegalEnums={pr['illegalEnumTotal']}) | zod={zod_str}",
        f"  Attribution: unknownDmg={at['unknownDamage']}, unknownHeal={at['unknownHeal']} (combined={at['unknownHpCombined']}), weatherDmg={at['weatherDamage']}, unparsed={at['unparsedCaptionsTotal']}",
        f"  Inference:   conflictGames={inf['conflictGames']}/{ov['replayedOk']} ({inf['conflictGamesRate']*100:.1f}%, {inf['conflictMembers']} foes) | "
        f"dmg={inf['damageObsTotal']} (accepted={inf['damageObsAccepted']}, impossible={inf['damageObsImpossible']}={inf['damageObsImpossibleRate']*100:.1f}%, unsupported={inf['damageObsUnsupported']})",
        f"  Channels:    speedObs={inf['speedObsTotal']}, hpClues={inf['hpCluesTotal']} {inf['hpCluesByKind']}",
        f"  Verifier:    checks={sv['checksTotal']}, cands={sv['candidatesTotal']}, elim={sv['eliminatedTotal']} ({sv['eliminatedRate']*100:.1f}%), allFail={sv['allFailChecks']}/{sv['checksTotal']} ({sv['allFailRate']*100:.1f}%, {sv['allFailGames']} games)",
        f"  Warnings:    total={wi['perTurnWarningsTotal']} across {wi['gamesWithWarnings']} games",
        f"  Integrity:   turns={wi['integrityTurnStatus']} | taintedGames={wi['gamesWithTaintedTurn']}, stickyGames={wi['gamesWithStickyTaintedTurn']} | taintedObs skipped={wi['taintedObservationsSkipped']} admitted={wi['taintedObservationsAdmitted']}",
        f"  FalseExcl:   reveals={rf['revealsTotal']} | hard={rf['hardFalseExclusionsCount']}, zeroLik={rf['zeroLikelihoodFalseExclusionsCount']}",
        f"  MineRecall:  entry={mc['entryAbilitiesDetected']}/{mc['entryAbilitiesOpportunities']} ({mc['entryAbilitiesRecall']*100:.1f}%), intimidate={mc['intimidateDetected']}/{mc['intimidateOpportunities']} ({mc['intimidateRecall']*100:.1f}%)",
        f"  Latency ms:  all p50={lt['all']['p50Ms']} p90={lt['all']['p90Ms']} max={lt['all']['maxMs']} | "
        f"single p50={lt['single']['p50Ms']} p90={lt['single']['p90Ms']} | "
        f"double p50={lt['double']['p50Ms']} p90={lt['double']['p90Ms']}",
    ]
    return "\n".join(lines)
