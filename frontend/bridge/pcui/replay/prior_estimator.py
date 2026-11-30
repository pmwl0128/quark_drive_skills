"""Team-level real-team library conditional posterior + ladder marginal posterior estimator.

Produces two explicitly separated probability distributions per opponent member (respecting
project discipline: never silently conflate real-team joint sets with ladder marginals):
  1. `realTeamPosterior`: conditioned on the opponent's 6-member preview co-occurrence in the
     current-rule real-team library, filtered by confirmed/excluded items, abilities, revealed
     moves, Mega status, and damage/speed/HP inference compatibility. Optionally returns top
     desensitized reference teams (`matchedTeams`) according to `detailLevel` / request options.
  2. `ladderPosterior`: current-season official in-game `details_*` panels conditioned on
     confirmed/excluded facts and damage/speed/HP posterior weights.
  3. `representativeSets`: Top-K executable concrete sets for live matchup/damage computation.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from .damage_infer import FoeInferenceReport
from .dex_runtime import DexRuntime, get_dex_runtime
from .state import MemberState
from .team_index import FormatReplayIndex, IndexedMember, IndexedTeam


def _member_compatible_with_hard_facts(
    lib_m: IndexedMember,
    foe: MemberState,
    *,
    foe_mega_used: bool,
    dex: DexRuntime,
) -> tuple[bool, float]:
    """Check whether a library member record fits observed hard facts on `foe`.

    Returns `(is_hard_compatible, soft_weight_multiplier)`.
    """
    if foe.mega_evolved:
        if lib_m.battle_form != foe.battle_form:
            return False, 0.0
    elif foe.battle_form != foe.base_species:
        if lib_m.battle_form != foe.battle_form:
            return False, 0.0

    # Confirmed original item vs excluded items
    if foe.confirmed_item is not None and not foe.item_swapped:
        if lib_m.item != foe.confirmed_item:
            return False, 0.0
    elif lib_m.item and lib_m.item in foe.excluded_items:
        return False, 0.0

    # Confirmed ability vs excluded abilities
    if foe.confirmed_ability is not None:
        if lib_m.ability != foe.confirmed_ability:
            return False, 0.0
    elif lib_m.ability and lib_m.ability in foe.excluded_abilities:
        return False, 0.0

    # Revealed moves must be a subset of the candidate set's moves
    if foe.revealed_moves:
        lib_moves = lib_m.moves_set or frozenset(lib_m.moves)
        if not lib_moves:
            return False, 0.0
        for mv in foe.revealed_moves:
            if mv not in lib_moves:
                return False, 0.0

    # Single-Mega-per-battle soft demotion: teams may register 2 Mega Stones, but once another
    # member Mega-evolved this game, a second Mega Stone build on this member is down-weighted.
    mult = 1.0
    if foe_mega_used and not foe.mega_evolved:
        if lib_m.is_mega:
            mult *= 0.15
    # Calibrated soft silent-evidence factors (never zeroing feasibility or writing excluded_*).
    if foe.confirmed_item is None and lib_m.item and lib_m.item in foe.soft_item_factors:
        mult *= max(1e-4, float(foe.soft_item_factors[lib_m.item]))
    if foe.confirmed_ability is None and lib_m.ability and lib_m.ability in foe.soft_ability_factors:
        mult *= max(1e-4, float(foe.soft_ability_factors[lib_m.ability]))
    return True, mult


SHOWDOWN_CONTRADICTED_WEIGHT = 0.02


def candidate_set_signature(
    *,
    battle_form: str | None,
    item: str | None,
    ability: str | None,
    nature: str | None,
    spread: dict[str, Any] | None,
) -> tuple[Any, ...]:
    """Canonical signature uniquely identifying a candidate configuration (including 6-axis SP when present)."""
    base = (battle_form or "", item or "", ability or "", nature or "")
    if not spread:
        return base
    return (
        *base,
        int(spread.get("hp", 0)),
        int(spread.get("atk", 0)),
        int(spread.get("def", 0)),
        int(spread.get("spa", 0)),
        int(spread.get("spd", 0)),
        int(spread.get("spe", 0)),
    )


def _matches_sig_set(
    sig_set: set[tuple[Any, ...]] | None,
    *,
    battle_form: str | None,
    item: str | None,
    ability: str | None,
    nature: str | None,
    spread: dict[str, Any] | None,
) -> bool:
    if not sig_set:
        return False
    full_sig = candidate_set_signature(
        battle_form=battle_form, item=item, ability=ability, nature=nature, spread=spread,
    )
    if full_sig in sig_set:
        return True
    # Match spread-less 4-tuple signatures only when either side lacked explicit SPs
    if not spread:
        short = (battle_form or "", item or "", ability or "", nature or "")
        return short in sig_set or any(s[:4] == short for s in sig_set)
    return (battle_form or "", item or "", ability or "", nature or "") in sig_set


def _build_inf_lookup(inf: FoeInferenceReport | None) -> tuple[
    dict[str, tuple[bool, float]],
    dict[str, tuple[bool, float]],
    dict[str, tuple[bool, float]],
    tuple[tuple[str, int, int, list[float] | None], ...],
] | None:
    """Pre-extract O(1) lookup tables from a FoeInferenceReport once per turn."""
    if inf is None or inf.state != "ready":
        return None
    nat_map = {r["name"]: (bool(r["feasible"]), max(0.05, float(r["share"]))) for r in inf.nature_shares}
    it_map = {r["name"]: (bool(r["feasible"]), max(0.05, float(r["share"]))) for r in inf.item_shares}
    ab_map = {r["name"]: (bool(r["feasible"]), max(0.05, float(r["share"]))) for r in inf.ability_shares}
    obs_stats: list[tuple[str, int, int, list[float] | None]] = []
    for stat in ("hp", "atk", "def", "spa", "spd", "spe"):
        sr = inf.stat_ranges.get(stat)
        if sr and sr.get("observed") and sr.get("lo") is not None and sr.get("hi") is not None:
            mass = sr.get("mass")
            obs_stats.append((stat, int(sr["lo"]), int(sr["hi"]), mass if isinstance(mass, list) else None))
    return nat_map, it_map, ab_map, tuple(obs_stats)


def _inference_compat_weight(
    lib_m: IndexedMember,
    inf: FoeInferenceReport | None,
    *,
    lookup: tuple[
        dict[str, tuple[bool, float]],
        dict[str, tuple[bool, float]],
        dict[str, tuple[bool, float]],
        tuple[tuple[str, int, int, list[float] | None], ...],
    ] | None = None,
) -> float:
    """Multiply by continuous Bayesian posterior compatibility from damage + speed + HP clues."""
    lk = lookup if lookup is not None else _build_inf_lookup(inf)
    if lk is None:
        return 1.0
    nat_map, it_map, ab_map, obs_stats = lk
    w = 1.0
    if lib_m.nature:
        nr = nat_map.get(lib_m.nature)
        if nr is not None:
            if not nr[0]:
                return 0.0
            w *= nr[1]
    if lib_m.item:
        ir = it_map.get(lib_m.item)
        if ir is not None:
            if not ir[0]:
                return 0.0
            w *= ir[1]
    if lib_m.ability:
        ar = ab_map.get(lib_m.ability)
        if ar is not None:
            if not ar[0]:
                return 0.0
            w *= ar[1]
    if lib_m.spread and obs_stats:
        sp_d = lib_m.spread
        for stat, lo, hi, mass in obs_stats:
            val = sp_d.get(stat, 0)
            if not lo <= val <= hi:
                return 0.0
            if mass is not None and 0 <= val < len(mass):
                mv = mass[val]
                if mv <= 0.0:
                    return 0.0
                w *= 0.05 if mv < 0.05 else mv
    return w


def _top_normalized(weights: dict[str, float], limit: int = 10) -> list[dict[str, Any]]:
    total = sum(v for v in weights.values() if v > 0.0)
    if total <= 0.0:
        return []
    items = sorted(((k, v) for k, v in weights.items() if v > 0.0), key=lambda kv: (-kv[1], kv[0]))
    return [{"name": k, "probability": round(v / total, 4)} for k, v in items[:limit]]


def _serialize_matched_team(team: IndexedTeam, overlap: int, score: float) -> dict[str, Any]:
    return {
        "teamId": team.team_id,
        "previewOverlap": overlap,
        "weight": round(score, 4),
        "season": team.season,
        "rule": team.rule,
        "fetchedAt": team.fetched_at,
        "performance": team.performance,
        "pokemon": [
            {
                "species": m.species,
                "battleForm": m.battle_form,
                "item": m.item,
                "ability": m.ability,
                "nature": m.nature,
                "moves": list(m.moves),
                "spread": m.spread,
            }
            for m in team.members
        ],
    }


def _estimate_ladder_posterior(
    *,
    foe: MemberState,
    inf: FoeInferenceReport | None,
    index: FormatReplayIndex,
    dex: DexRuntime,
) -> dict[str, Any]:
    meta = index.meta_prior_for(foe.battle_form, dex)
    if meta is None:
        return {
            "available": False,
            "rank": None,
            "usagePct": None,
            "items": [],
            "abilities": [],
            "natures": [],
            "moves": [],
            "unseenMoves": [],
            "spreads": [],
        }

    inf_item_share = {r["name"]: r for r in (inf.item_shares if inf and inf.state == "ready" else [])}
    inf_ab_share = {r["name"]: r for r in (inf.ability_shares if inf and inf.state == "ready" else [])}
    inf_nat_share = {r["name"]: r for r in (inf.nature_shares if inf and inf.state == "ready" else [])}
    bf_fact = dex.pokemon(foe.battle_form)

    # Items
    item_w: dict[str, float] = {}
    if foe.confirmed_item is not None and not foe.item_swapped:
        item_w[foe.confirmed_item] = 1.0
    else:
        for name, pct in meta.items:
            if name in foe.excluded_items:
                continue
            it_fact = dex.item(name)
            if bf_fact and not bf_fact.is_mega and it_fact and it_fact.required_by:
                continue
            ir = inf_item_share.get(name)
            if ir is not None and not ir["feasible"]:
                continue
            if ir is not None:
                item_w[name] = ir["share"]
            else:
                soft_m = max(1e-4, float(foe.soft_item_factors.get(name, 1.0)))
                item_w[name] = (pct / 100.0) * soft_m

    # Abilities
    ab_w: dict[str, float] = {}
    if foe.confirmed_ability:
        ab_w[foe.confirmed_ability] = 1.0
    else:
        for name, pct in meta.abilities:
            if name in foe.excluded_abilities:
                continue
            if bf_fact and name not in bf_fact.abilities:
                continue
            ar = inf_ab_share.get(name)
            if ar is not None and not ar["feasible"]:
                continue
            if ar is not None:
                ab_w[name] = ar["share"]
            else:
                soft_a = max(1e-4, float(foe.soft_ability_factors.get(name, 1.0)))
                ab_w[name] = (pct / 100.0) * soft_a

    # Natures
    nat_w: dict[str, float] = {}
    if foe.nature:
        nat_w[foe.nature] = 1.0
    else:
        for name, pct in meta.natures:
            nr = inf_nat_share.get(name)
            if nr is not None and not nr["feasible"]:
                continue
            nat_w[name] = (nr["share"] if nr is not None else pct / 100.0)

    # Moves & unseen moves (preserve raw marginal percentages; clear unseenMoves once 4 moves are revealed)
    revealed_set = set(foe.revealed_moves)
    moves_out = [
        {"name": mv, "ladderPct": pct, "revealed": mv in revealed_set}
        for mv, pct in meta.moves[:12]
    ]
    unseen_moves = (
        []
        if len(revealed_set) >= 4
        else [
            {"name": mv, "ladderPct": pct}
            for mv, pct in meta.moves[:12]
            if mv not in revealed_set
        ]
    )

    # Spreads filtered by observed stat ranges when available
    spreads_out: list[dict[str, Any]] = []
    for sp, pct in meta.spreads[:8]:
        feasible = True
        if inf and inf.state == "ready":
            for stat in ("hp", "atk", "def", "spa", "spd", "spe"):
                sr = inf.stat_ranges.get(stat)
                if sr and sr.get("observed") and sr.get("lo") is not None and sr.get("hi") is not None:
                    if not sr["lo"] <= int(sp.get(stat, 0)) <= sr["hi"]:
                        feasible = False
                        break
        spreads_out.append({"spread": sp, "ladderPct": pct, "feasible": feasible})

    return {
        "available": True,
        "season": index.season,
        "updatedAt": meta.updated_at,
        "rank": meta.rank,
        "usagePct": meta.usage_pct,
        "items": _top_normalized(item_w, 8),
        "abilities": _top_normalized(ab_w, 6),
        "natures": _top_normalized(nat_w, 8),
        "moves": moves_out,
        "unseenMoves": unseen_moves[:8],
        "spreads": spreads_out,
    }


def estimate_team_and_member_priors(
    *,
    foe_team: list[MemberState],
    inferences: dict[int, FoeInferenceReport],
    foe_mega_used: bool,
    index: FormatReplayIndex,
    dex: DexRuntime | None = None,
    top_k_sets: int = 2,
    include_matched_teams: bool = False,
    matched_teams_limit: int = 5,
    detail_level: str = "standard",
    showdown_penalties: dict[int, set[tuple[Any, ...]]] | None = None,
    showdown_verified: dict[int, set[tuple[Any, ...]]] | None = None,
) -> tuple[dict[str, Any], dict[int, dict[str, Any]]]:
    """Compute team-level co-occurrence priors and per-foe dual-perspective posteriors."""
    dex = dex or get_dex_runtime()
    sd_pen = showdown_penalties or {}
    sd_ok = showdown_verified or {}
    preview_bases = {m.base_species for m in foe_team}
    foe_by_base = {m.base_species: m for m in foe_team}

    # Pre-extract per-foe inference lookup maps once per call (avoids rebuilding dicts thousands of times).
    inf_lookups = {foe.index: _build_inf_lookup(inferences.get(foe.index)) for foe in foe_team}

    # Gather union of candidate library team indices touching any preview species.
    candidate_ids: set[int] = set()
    for base in preview_bases:
        candidate_ids.update(index.by_base_species.get(base, ()))

    # Score teams by preview overlap + cross-member compatibility.
    scored_strict: list[tuple[int, float, IndexedTeam]] = []
    max_overlap_all = 0
    max_overlap_strict = 0
    for t_idx in candidate_ids:
        team = index.teams[t_idx]
        overlap = len(team.base_species_set & preview_bases)
        if overlap == 0:
            continue
        if overlap > max_overlap_all:
            max_overlap_all = overlap
        # Co-occurrence weight emphasizes high preview overlap while staying smooth.
        co_weight = float(8 ** (overlap - 1))
        team_compat = 1.0
        ok = True
        for lib_m in team.members:
            foe_m = foe_by_base.get(lib_m.base_species)
            if foe_m is None:
                continue
            hard_ok, soft_m = _member_compatible_with_hard_facts(
                lib_m, foe_m, foe_mega_used=foe_mega_used, dex=dex,
            )
            if not hard_ok:
                ok = False
                break
            inf_w = _inference_compat_weight(lib_m, None, lookup=inf_lookups.get(foe_m.index))
            if inf_w <= 0.0:
                ok = False
                break
            foe_pen = sd_pen.get(foe_m.index)
            sd_mult = (
                SHOWDOWN_CONTRADICTED_WEIGHT
                if foe_pen and _matches_sig_set(
                    foe_pen,
                    battle_form=lib_m.battle_form,
                    item=lib_m.item,
                    ability=lib_m.ability,
                    nature=lib_m.nature,
                    spread=lib_m.spread,
                )
                else 1.0
            )
            team_compat *= soft_m * inf_w * sd_mult
        if ok:
            if overlap > max_overlap_strict:
                max_overlap_strict = overlap
            scored_strict.append((overlap, co_weight * team_compat, team))

    scored_strict.sort(key=lambda row: (-row[0], -row[1], row[2].team_id))

    # Build per-foe real-team posterior & ladder posterior & executable representative sets.
    per_foe: dict[int, dict[str, Any]] = {}
    for foe in foe_team:
        inf = inferences.get(foe.index)
        foe_lk = inf_lookups.get(foe.index)
        foe_sd_pen = sd_pen.get(foe.index)
        foe_sd_ok = sd_ok.get(foe.index)
        # Aggregate from strict co-occurrence teams first; fall back to single-species library if empty.
        pool_rows: list[tuple[IndexedMember, float, int]] = []
        fallback_level = "team_cooccurrence"
        for overlap, t_weight, team in scored_strict:
            for lib_m in team.members:
                if lib_m.base_species == foe.base_species and lib_m.template_eligible:
                    pool_rows.append((lib_m, t_weight, overlap))

        if not pool_rows:
            fallback_level = "species_library"
            for t_idx in index.by_base_species.get(foe.base_species, ()):
                team = index.teams[t_idx]
                for lib_m in team.members:
                    if lib_m.base_species != foe.base_species or not lib_m.template_eligible:
                        continue
                    hard_ok, soft_m = _member_compatible_with_hard_facts(
                        lib_m, foe, foe_mega_used=foe_mega_used, dex=dex,
                    )
                    if not hard_ok:
                        continue
                    inf_w = _inference_compat_weight(lib_m, None, lookup=foe_lk)
                    if inf_w <= 0.0:
                        continue
                    sd_mult = (
                        SHOWDOWN_CONTRADICTED_WEIGHT
                        if foe_sd_pen and _matches_sig_set(
                            foe_sd_pen,
                            battle_form=lib_m.battle_form,
                            item=lib_m.item,
                            ability=lib_m.ability,
                            nature=lib_m.nature,
                            spread=lib_m.spread,
                        )
                        else 1.0
                    )
                    pool_rows.append((lib_m, soft_m * inf_w * sd_mult, 1))

        if not pool_rows:
            fallback_level = "ladder_marginal"

        item_w: dict[str, float] = defaultdict(float)
        ab_w: dict[str, float] = defaultdict(float)
        nat_w: dict[str, float] = defaultdict(float)
        move_w: dict[str, float] = defaultdict(float)
        # Cluster by (battle_form, item, ability, nature, sorted_moves)
        cluster_w: dict[tuple, float] = defaultdict(float)
        cluster_count: dict[tuple, int] = defaultdict(int)
        cluster_overlap_sum: dict[tuple, int] = defaultdict(int)
        cluster_spreads: dict[tuple, dict[tuple[int, ...], float]] = defaultdict(lambda: defaultdict(float))
        total_w = 0.0
        for lib_m, w, overlap in pool_rows:
            total_w += w
            if lib_m.item:
                item_w[lib_m.item] += w
            if lib_m.ability:
                ab_w[lib_m.ability] += w
            if lib_m.nature:
                nat_w[lib_m.nature] += w
            for mv in lib_m.moves:
                move_w[mv] += w
            ckey = (lib_m.battle_form, lib_m.item or "", lib_m.ability or "", lib_m.nature or "", tuple(sorted(lib_m.moves)))
            cluster_w[ckey] += w
            cluster_count[ckey] += 1
            cluster_overlap_sum[ckey] += overlap
            if lib_m.spread is not None:
                skey = tuple(int(lib_m.spread.get(k, 0)) for k in ("hp", "atk", "def", "spa", "spd", "spe"))
                cluster_spreads[ckey][skey] += w

        revealed_set = set(foe.revealed_moves)
        # Conditional move presence probability = weight of sets containing move / total_w (NOT normalized to sum to 1, since each mon has 4 moves!)
        moves_prob = sorted(
            (
                {"name": mv, "probability": round(w / total_w, 4), "revealed": mv in revealed_set}
                for mv, w in move_w.items()
                if total_w > 0.0
            ),
            key=lambda r: (-r["probability"], r["name"]),
        )
        unseen_moves = [] if len(revealed_set) >= 4 else [r for r in moves_prob if not r["revealed"]]

        # Top candidate joint sets
        sorted_clusters = sorted(cluster_w.items(), key=lambda kv: (-kv[1], -cluster_count[kv[0]], kv[0]))
        meta = index.meta_prior_for(foe.battle_form, dex)
        meta_default_spread = meta.spreads[0][0] if (meta and meta.spreads) else {"hp": 0, "atk": 0, "def": 0, "spa": 0, "spd": 0, "spe": 0}
        candidate_sets: list[dict[str, Any]] = []
        set_limit = 5 if detail_level == "full" else (3 if detail_level == "standard" else 2)
        for ckey, cw in sorted_clusters[:set_limit]:
            bf, it_s, ab_s, nat_s, mvs = ckey
            sp_map = cluster_spreads.get(ckey)
            if sp_map:
                best_skey = max(sp_map.items(), key=lambda kv: kv[1])[0]
                spread = dict(zip(("hp", "atk", "def", "spa", "spd", "spe"), best_skey))
                spread_src = "real_team"
            else:
                spread = dict(meta_default_spread)
                spread_src = "ladder_fallback" if (meta and meta.spreads) else "zero_fallback"
            cnt = cluster_count[ckey]
            cand_entry: dict[str, Any] = {
                "battleForm": bf,
                "item": it_s or None,
                "ability": ab_s or None,
                "nature": nat_s or None,
                "moves": list(mvs),
                "spread": spread,
                "spreadSource": spread_src,
                "probability": round(cw / total_w, 4) if total_w > 0.0 else 0.0,
                "sampleCount": cnt,
                "avgPreviewOverlap": round(cluster_overlap_sum[ckey] / cnt, 2),
                "source": "real_team",
            }
            if _matches_sig_set(foe_sd_pen, battle_form=bf, item=it_s, ability=ab_s, nature=nat_s, spread=spread):
                cand_entry["showdownVerified"] = False
            elif _matches_sig_set(foe_sd_ok, battle_form=bf, item=it_s, ability=ab_s, nature=nat_s, spread=spread):
                cand_entry["showdownVerified"] = True
            candidate_sets.append(cand_entry)

        ladder_post = _estimate_ladder_posterior(foe=foe, inf=inf, index=index, dex=dex)

        # Build executable Top-K representative sets for matchup calculation.
        rep_sets: list[dict[str, Any]] = list(candidate_sets[:top_k_sets])
        if not rep_sets:
            # Construct honest ladder/inference fallback set so live matchup still computes cleanly.
            bf_fact = dex.pokemon(foe.battle_form)
            fb_item = foe.confirmed_item if foe.confirmed_item is not None else (
                (bf_fact.required_item if (bf_fact and bf_fact.is_mega) else None)
                or (ladder_post["items"][0]["name"] if ladder_post["items"] else None)
            )
            fb_ab = foe.confirmed_ability or (
                ladder_post["abilities"][0]["name"]
                if ladder_post["abilities"]
                else (bf_fact.abilities[0] if (bf_fact and bf_fact.abilities) else None)
            )
            fb_nat = foe.nature or (
                inf.most_likely["nature"]
                if (inf and inf.most_likely)
                else (ladder_post["natures"][0]["name"] if ladder_post["natures"] else "Serious")
            )
            fb_spread = (
                dict(inf.most_likely["spread"])
                if (inf and inf.most_likely)
                else dict(meta_default_spread)
            )
            fb_moves = list(foe.revealed_moves)
            for mr in ladder_post["unseenMoves"]:
                if len(fb_moves) >= 4:
                    break
                if mr["name"] not in fb_moves:
                    fb_moves.append(mr["name"])
            rep_sets.append({
                "battleForm": foe.battle_form,
                "item": fb_item,
                "ability": fb_ab,
                "nature": fb_nat,
                "moves": fb_moves[:4],
                "spread": fb_spread,
                "spreadSource": "inference_map" if (inf and inf.most_likely) else "ladder_fallback",
                "probability": 1.0,
                "sampleCount": 0,
                "source": "ladder_fallback",
            })

        real_team_post: dict[str, Any] = {
            "basis": fallback_level,
            "sampleSets": len(pool_rows),
            "candidateSets": candidate_sets,
            "items": _top_normalized(item_w, 8),
            "abilities": _top_normalized(ab_w, 6),
            "natures": _top_normalized(nat_w, 8),
            "moves": moves_prob[:12] if detail_level != "compact" else moves_prob[:6],
            "unseenMoves": unseen_moves[:8] if detail_level != "compact" else unseen_moves[:4],
        }
        per_foe[foe.index] = {
            "realTeamPosterior": real_team_post,
            "ladderPosterior": ladder_post,
            "representativeSets": rep_sets,
        }

    # Team-level summary & optional matched reference teams (tiered by detail_level / include_matched_teams)
    emit_teams = include_matched_teams or detail_level == "full"
    team_cap = matched_teams_limit if include_matched_teams else (5 if detail_level == "full" else 0)
    team_priors: dict[str, Any] = {
        "rule": index.rule,
        "season": index.season,
        "format": index.format,
        "libraryTeamTotal": len(index.teams),
        "scannedTeams": len(candidate_ids),
        "maxPreviewOverlapAll": max_overlap_all,
        "maxPreviewOverlapCompatible": max_overlap_strict,
        "strictMatchedTeams": len(scored_strict),
        "matchedTeamsIncluded": bool(emit_teams and team_cap > 0),
        "matchedTeams": (
            [_serialize_matched_team(t, ov, sc) for ov, sc, t in scored_strict[:team_cap]]
            if (emit_teams and team_cap > 0)
            else []
        ),
    }
    return team_priors, per_foe
