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
        if rep.get("item") is not None and not mon.get("item") and not mon.get("itemGone"):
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
    if summary.is_terminal_faint_turn or summary.has_rng_action_gate or summary.has_unobserved_active_action:
        return [], {}, {}, {}
    # Phase 1b per-slot integrity gate (§6.2 & §7.1 P0/P1):
    # Skip turns with HUD/empty-slot structural mismatches or mine-side taint, and isolate per-foe tainted/sticky slots.
    tainted_slots = set(summary.tainted_slots or ())
    sticky_foes = set(summary.sticky_tainted_foes or ())
    if summary.has_hud_mismatch or summary.has_empty_slot_action:
        return [], {}, {}, {}
    if not tainted_slots and summary.has_unknown_hp_event:
        return [], {}, {}, {}
    if any(s.startswith("mine_") for s in tainted_slots):
        return [], {}, {}, {}
    if any(m.sticky_tainted for m in state.mine_team if m.active_slot is not None):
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

    # Legal global aura / weather / terrain abilities (derived from dex_mechanics + active dex)
    _global_aura = (
        set(state.mechanics.weather_abilities)
        | set(state.mechanics.terrain_abilities)
        | {
            ab for ab in ("Power Spot", "Battery", "Steely Spirit", "Fairy Aura", "Aura Break")
            if ab in state.dex.ability_map
        }
    )
    _trigger_items = frozenset(("Life Orb", "Leftovers", "Sitrus Berry", "Rocky Helmet"))
    no_cross_coupling = (
        summary.non_move_hp_event_count == 0
        and not summary.has_switch_or_faint
        and not summary.has_field_or_side_change
        and not summary.has_ability_or_item_trigger
        and not summary.has_status_or_volatile_change
        and not summary.has_eot_residual
        and not any(a and a.get("mega") for a in (*summary.mine_actions, *summary.foe_actions))
    )

    for slot_pos, foe_idx in enumerate(active_foe_orig_indices):
        foe_slot = "foe_b" if slot_pos == 1 else "foe_a"
        if foe_slot in tainted_slots or foe_idx in sticky_foes:
            continue
        if state.format == "single" and tainted_slots:
            continue
        # Skip verifying an outgoing foe that voluntarily switched out at turn start
        foe_act = summary.foe_actions[slot_pos] if slot_pos < len(summary.foe_actions) else None
        if isinstance(foe_act, dict) and foe_act.get("kind") == "switch":
            continue
        fp = per_foe_priors.get(foe_idx)
        if not fp:
            continue
        foe_mon = state.foe_team[foe_idx]
        if foe_mon.sticky_tainted:
            continue
        # Channel-complete gating for "absence of trigger" contradictions (§7.1 P0):
        # - lifeOrb: enabled on clean turns (already passed contamination gate).
        # - leftovers: disable in HUD-reconciled turns when Sand or Burn can net-cancel +1/16 vs -1/16,
        #   or when the foe ended fainted/off-field.
        # - sitrusBerry: disable when foe fainted mid-turn (brief mid-double-up berry heal may not settle).
        # - rockyHelmet: enabled only when a contact move occurred this turn.
        canceling_eot = (
            summary.has_end_of_turn_hud
            and (state.weather == "Sand" or foe_mon.status == "Burned")
        )
        check_triggers = {
            "lifeOrb": True,
            "leftovers": (not canceling_eot) and (not foe_mon.fainted),
            "sitrusBerry": not foe_mon.fainted,
            "rockyHelmet": bool(summary.has_contact_move),
        }
        # Verify both representativeSets and top real-team candidateSets (deduplicated by set signature),
        # with item-diversity selection so a homogeneous top-K (e.g. all Sitrus Berry or all Red Card)
        # still verifies contrasting legal items instead of collapsing into uninformative allFail.
        candidates: list[dict[str, Any]] = []
        seen_sigs: set[tuple[Any, ...]] = set()
        dedup_pool: list[dict[str, Any]] = []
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
            dedup_pool.append(s)

        if foe_mon.confirmed_item is None and not foe_mon.item_consumed and not foe_mon.item_knocked_off and len(dedup_pool) >= 1:
            # Take top 3 by posterior, then fill remaining slots with highest-ranked sets carrying distinct items
            primary_cap = min(max(1, max_candidates_per_foe - 2), len(dedup_pool))
            chosen_indices: set[int] = set()
            seen_items: set[str] = set()
            for idx_p in range(primary_cap):
                candidates.append(dedup_pool[idx_p])
                chosen_indices.add(idx_p)
                seen_items.add(str(dedup_pool[idx_p].get("item") or ""))
            for idx_p, s in enumerate(dedup_pool):
                if len(candidates) >= max_candidates_per_foe:
                    break
                if idx_p in chosen_indices:
                    continue
                it_p = str(s.get("item") or "")
                if it_p not in seen_items:
                    candidates.append(s)
                    chosen_indices.add(idx_p)
                    seen_items.add(it_p)
            for idx_p, s in enumerate(dedup_pool):
                if len(candidates) >= max_candidates_per_foe:
                    break
                if idx_p not in chosen_indices:
                    candidates.append(s)
                    chosen_indices.add(idx_p)
            # If every surviving library set carries a mandatory-trigger item (e.g. Sitrus Berry / Leftovers / Red Card),
            # include a contrasting top-ladder alternative item probe so real contradictions eliminate cleanly.
            _mandatory_probe_items = _trigger_items | frozenset(("Red Card", "Eject Button", "Focus Sash"))
            if seen_items and seen_items.issubset(_mandatory_probe_items) and candidates:
                alt_item: str | None = None
                for row in ((fp.get("ladderPosterior") or {}).get("items") or []):
                    nm = str(row.get("name") or "")
                    if nm and nm not in seen_items and nm not in foe_mon.excluded_items and nm not in _mandatory_probe_items:
                        alt_item = nm
                        break
                probe = deepcopy(candidates[0])
                probe["item"] = alt_item or ""
                if len(candidates) >= max_candidates_per_foe:
                    candidates[-1] = probe
                else:
                    candidates.append(probe)
        else:
            candidates = dedup_pool[:max_candidates_per_foe]

        # §7.2 Measure 3: skip full-turn Showdown replay on pure direct-damage turns with no cross-event
        # coupling and no checkable mandatory item trigger (already solved bit-exact by calc_sweep + speed_infer).
        if no_cross_coupling:
            has_trigger_cand = any((c.get("item") or "") in _trigger_items for c in candidates)
            if not has_trigger_cand and (
                summary.move_count <= 1
                or (state.format == "single" and summary.move_count <= 2)
            ):
                continue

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
                "hasFirstItemTriggered": bool(summary.has_first_item_triggered),
                "observed": {
                    "mineHpChecks": scoped_mine_checks,
                    "foeHpChecks": [c for c in summary.foe_hp_checks if c["origIndex"] == foe_idx],
                    "observedTriggers": foe_triggers,
                    "checkTriggers": check_triggers,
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
