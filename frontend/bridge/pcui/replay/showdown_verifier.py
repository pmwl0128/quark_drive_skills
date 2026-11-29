"""Showdown Champions full-turn candidate replay verifier.

After the static 4-channel SP solver and team-library prior rank candidate sets for each active
opponent slot, this module replays the observed turn's actions inside the real Pokémon Showdown
Champions `Battle` engine to filter or flag candidate sets whose full-turn interactions contradict
the recording (e.g., Life Orb recoil / Leftovers heal / Sitrus Berry / Rocky Helmet failing to
trigger when Showdown proves they must; double-up + mid-turn berry HP envelopes; dynamic speed
order; Protect + spread interactions; Parental Bond / multi-hit moves).
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from .dex_runtime import DexRuntime
from .hp_reading import hp_interval, parse_hp_reading
from .ncp_pool import NcpEnginePool, get_ncp_pool
from .prior_estimator import candidate_set_signature
from .state import ChampionsBattleState, DeductionNote, TurnActionSummary


def _apply_candidate_to_pre_state(
    pre_state: dict[str, Any],
    *,
    foe_orig_index: int,
    candidate_set: dict[str, Any],
    other_top_sets: dict[int, dict[str, Any]],
    dex: DexRuntime | None = None,
    ncp: NcpEnginePool | None = None,
) -> tuple[dict[str, Any], int] | None:
    p2_map: list[int] = list(pre_state.get("p2IndexMap") or [])
    if foe_orig_index not in p2_map:
        return None
    sd_target_idx = p2_map.index(foe_orig_index)
    st = deepcopy(pre_state)
    p2_team = st.get("p2Team") or []
    for sd_idx, orig_idx in enumerate(p2_map):
        if sd_idx >= len(p2_team):
            continue
        rep = candidate_set if orig_idx == foe_orig_index else other_top_sets.get(orig_idx)
        if not rep:
            continue
        mon = p2_team[sd_idx]
        if rep.get("item") is not None and not mon.get("item"):
            mon["item"] = rep["item"] or ""
        if rep.get("ability") and not mon.get("ability"):
            mon["ability"] = rep["ability"]
        if rep.get("nature"):
            mon["nature"] = rep["nature"]
        if rep.get("spread"):
            mon["sps"] = dict(rep["spread"])
        if rep.get("moves"):
            merged = list(dict.fromkeys([*(mon.get("moves") or []), *rep["moves"]]))[:4]
            mon["moves"] = merged
        # Recompute curHP / [curHPLo, curHPHi] from official hpReading against candidate's real maxHP!
        # Without this, applying an hp SP > 0 spread leaves curHP stuck at the hp=0 maxHP, falsely
        # turning a 100%-HP opponent into 81%-99% and eliminating valid full-HP candidates.
        if not mon.get("fainted") and mon.get("hpReading") and dex is not None and ncp is not None:
            form_fact = dex.pokemon(str(mon.get("name") or ""))
            if form_fact is not None:
                hp_sp = max(0, min(32, int((mon.get("sps") or {}).get("hp", 0))))
                cand_max_hp = ncp.stat_hp_table(form_fact.stats["hp"])[hp_sp]
                reading = parse_hp_reading(mon["hpReading"])
                iv = hp_interval(reading, cand_max_hp)
                if iv is not None:
                    mon["curHP"] = (iv[0] + iv[1]) // 2
                    mon["curHPLo"] = iv[0]
                    mon["curHPHi"] = iv[1]
                else:
                    mon["curHP"] = cand_max_hp
                    mon["curHPLo"] = cand_max_hp
                    mon["curHPHi"] = cand_max_hp
    return st, sd_target_idx


def verify_turn_candidates(
    *,
    state: ChampionsBattleState,
    summary: TurnActionSummary | None,
    per_foe_priors: dict[int, dict[str, Any]],
    max_candidates_per_foe: int = 5,
    ncp: NcpEnginePool | None = None,
) -> tuple[list[DeductionNote], dict[int, dict[str, Any]], dict[int, set[tuple[Any, ...]]], dict[int, set[tuple[Any, ...]]]]:
    """Run Showdown full-turn replay verification for active foes and re-rank inconsistent sets.

    Returns `(deduction_notes, verification_summary_by_foe_index, contradicted_sigs_by_foe, verified_sigs_by_foe)`.
    Only records persistent `contradicted_sigs_by_foe` when at least one consistent candidate survived
    (protecting against off-library spreads where every known template fails).
    """
    if summary is None or not summary.has_active_moves or summary.any_miss_or_fail:
        return [], {}, {}, {}

    ncp = ncp or get_ncp_pool()
    # Build baseline Top-1 representative set map for non-target foe partners.
    top_rep_by_foe: dict[int, dict[str, Any]] = {}
    for f_idx, fp in per_foe_priors.items():
        reps = fp.get("representativeSets") or []
        if reps:
            top_rep_by_foe[f_idx] = reps[0]

    p2_map: list[int] = list(summary.pre_turn_state.get("p2IndexMap") or [])
    active_slots_count = 2 if state.format == "double" else 1
    active_foe_orig_indices = p2_map[:active_slots_count]

    batch_reqs: list[dict[str, Any]] = []
    batch_lookup: list[tuple[int, int, dict[str, Any]]] = []  # (foe_orig_idx, cand_pos, cand_set)

    for foe_idx in active_foe_orig_indices:
        fp = per_foe_priors.get(foe_idx)
        if not fp:
            continue
        # Verify both representativeSets and top real-team candidateSets (deduplicated by set signature).
        candidates: list[dict[str, Any]] = []
        seen_sigs: set[tuple[Any, ...]] = set()
        pool_sets = [
            *(fp.get("representativeSets") or []),
            *((fp.get("realTeamPosterior") or {}).get("candidateSets") or []),
        ]
        for s in pool_sets:
            sp = s.get("spread") or {}
            sig = (
                s.get("battleForm"),
                s.get("item"),
                s.get("ability"),
                s.get("nature"),
                sp.get("hp", 0), sp.get("atk", 0), sp.get("def", 0),
                sp.get("spa", 0), sp.get("spd", 0), sp.get("spe", 0),
            )
            if sig in seen_sigs:
                continue
            seen_sigs.add(sig)
            candidates.append(s)
            if len(candidates) >= max_candidates_per_foe:
                break

        for c_pos, cand in enumerate(candidates):
            built = _apply_candidate_to_pre_state(
                summary.pre_turn_state,
                foe_orig_index=foe_idx,
                candidate_set=cand,
                other_top_sets=top_rep_by_foe,
                dex=state.dex,
                ncp=ncp,
            )
            if built is None:
                continue
            cand_state, sd_target_idx = built
            foe_triggers = summary.observed_triggers_by_foe.get(foe_idx, [])
            # In Doubles, scope `mineHpChecks` to mine slots actually attacked by `foe_idx` (unless `foe_idx`
            # carries a global damage-modifying aura/weather/terrain ability) so a guessed partner template
            # cannot falsely eliminate an unrelated candidate on the other slot!
            _global_aura = {
                "Sword of Ruin", "Beads of Ruin", "Tablets of Ruin", "Vessel of Ruin",
                "Power Spot", "Battery", "Steely Spirit", "Fairy Aura", "Dark Aura", "Aura Break",
                "Drought", "Drizzle", "Sand Stream", "Snow Warning",
                "Electric Surge", "Grassy Surge", "Psychic Surge", "Misty Surge", "Neutralizing Gas",
            }
            if state.format == "double" and (cand.get("ability") or "") not in _global_aura:
                targeted_mine = set(summary.mine_targets_by_foe.get(foe_idx) or ())
                scoped_mine_checks = [c for c in summary.mine_hp_checks if c["origIndex"] in targeted_mine]
            else:
                scoped_mine_checks = summary.mine_hp_checks
            batch_reqs.append({
                "candidateId": f"foe{foe_idx}_c{c_pos}",
                "state": cand_state,
                "targetFoeIndex": sd_target_idx,
                "mineActions": [a or {"kind": "pass"} for a in summary.mine_actions],
                "foeActions": [a or {"kind": "pass"} for a in summary.foe_actions],
                "mineReplacements": list(summary.mine_replacements),
                "foeReplacements": list(summary.foe_replacements),
                "inertPass": True,
                "forceHit": True,
                "forceCrit": (True if (summary.any_crit and not summary.crit_targets) else False),
                **({"critTargets": list(summary.crit_targets)} if summary.crit_targets else {}),
                "speedsMightTie": True,
                "observed": {
                    "mineHpChecks": scoped_mine_checks,
                    "foeHpChecks": [c for c in summary.foe_hp_checks if c["origIndex"] == foe_idx],
                    "observedTriggers": foe_triggers,
                    "moveOrder": summary.observed_move_order,
                    "allowSpeedTie": True,
                },
            })
            batch_lookup.append((foe_idx, c_pos, cand))

    if not batch_reqs:
        return [], {}, {}, {}

    raw_results = ncp.verify_candidate_batch(batch_reqs)
    by_foe: dict[int, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
    for (foe_idx, _c_pos, cand), verdict in zip(batch_lookup, raw_results):
        by_foe.setdefault(foe_idx, []).append((cand, verdict))

    notes: list[DeductionNote] = []
    summaries: dict[int, dict[str, Any]] = {}
    persistent_contradicted: dict[int, set[tuple[Any, ...]]] = {}
    persistent_verified: dict[int, set[tuple[Any, ...]]] = {}

    for foe_idx, pairs in by_foe.items():
        foe_mon = state.foe_team[foe_idx]
        consistent_cnt = 0
        eliminated: list[dict[str, Any]] = []
        inconsistent_sigs: set[tuple[Any, ...]] = set()
        consistent_sigs: set[tuple[Any, ...]] = set()

        for cand, verdict in pairs:
            csig = candidate_set_signature(
                battle_form=cand.get("battleForm"),
                item=cand.get("item"),
                ability=cand.get("ability"),
                nature=cand.get("nature"),
                spread=cand.get("spread"),
            )
            if verdict.get("consistent", True):
                consistent_cnt += 1
                consistent_sigs.add(csig)
            else:
                inconsistent_sigs.add(csig)
                reasons = verdict.get("mismatchReasons") or []
                eliminated.append({
                    "item": cand.get("item"),
                    "ability": cand.get("ability"),
                    "nature": cand.get("nature"),
                    "reasons": reasons,
                })
                if reasons:
                    notes.append(DeductionNote(
                        turn=summary.turn,
                        event_index=None,
                        rule_id="showdown_candidate_eliminated",
                        target=foe_mon.battle_form,
                        summary=(
                            f"[Showdown Turn {summary.turn}] Candidate "
                            f"{cand.get('item') or 'No Item'}/{cand.get('ability') or '?'}/{cand.get('nature') or '?'} "
                            f"contradicts observed turn: {reasons[0]}"
                        ),
                        details={
                            "foeIndex": foe_idx,
                            "item": cand.get("item"),
                            "ability": cand.get("ability"),
                            "nature": cand.get("nature"),
                            "reasons": reasons,
                        },
                    ))

        if consistent_sigs:
            persistent_verified[foe_idx] = consistent_sigs
        if inconsistent_sigs and consistent_cnt > 0:
            persistent_contradicted[foe_idx] = inconsistent_sigs

        # Re-rank representativeSets in place using exact spread-aware signatures
        # (never drop all sets if every candidate failed — surface the conflict transparently instead).
        fp = per_foe_priors.get(foe_idx)
        if fp and inconsistent_sigs and consistent_cnt > 0:
            reps = fp.get("representativeSets") or []
            kept = [
                r for r in reps
                if candidate_set_signature(
                    battle_form=r.get("battleForm"), item=r.get("item"),
                    ability=r.get("ability"), nature=r.get("nature"), spread=r.get("spread"),
                ) not in inconsistent_sigs
            ]
            demoted = [
                {**r, "showdownVerified": False}
                for r in reps
                if candidate_set_signature(
                    battle_form=r.get("battleForm"), item=r.get("item"),
                    ability=r.get("ability"), nature=r.get("nature"), spread=r.get("spread"),
                ) in inconsistent_sigs
            ]
            fp["representativeSets"] = [{**r, "showdownVerified": True} for r in kept] + demoted
        elif fp:
            for r in fp.get("representativeSets") or []:
                r["showdownVerified"] = True if consistent_cnt > 0 else False

        summaries[foe_idx] = {
            "turn": summary.turn,
            "engine": "pokemon-showdown-champions",
            "checked": len(pairs),
            "consistent": consistent_cnt,
            "eliminated": eliminated,
        }

    return notes, summaries, persistent_contradicted, persistent_verified
