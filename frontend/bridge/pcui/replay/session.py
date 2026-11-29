"""Stateful turn-by-turn ReplaySession orchestrator with portable snapshot export/import and idempotent CAS.

Completely decoupled from HTTP/FastAPI transport so the exact same session engine powers:
  - Public REST API (`/api/replay/v1/...`)
  - Local bridge debug routes
  - Local debugging CLI (`python -m pcui replay ...`)
  - Future WebSocket wrapper if ever needed
"""
from __future__ import annotations

import hashlib
import json
import secrets
from copy import deepcopy
from typing import Any

from .damage_infer import FoeInferenceReport, infer_foe_member
from .dex_runtime import DexRuntime, get_dex_runtime
from .matchup_engine import compute_matchup_matrix
from .ncp_pool import NcpEnginePool, get_ncp_pool
from .prior_estimator import estimate_team_and_member_priors
from .showdown_adapter import parse_showdown_lines
from .showdown_verifier import verify_turn_candidates
from .state import (
    ChampionsBattleState,
    DamageObservation,
    DeductionNote,
    HpClueObservation,
    ReplayInputError,
    SpeedOrderObservation,
    TurnActionSummary,
    TurnEvidenceBundle,
)
from .team_index import FormatReplayIndex, ReplayIndexManager, get_index_manager


def _req_digest(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class ReplaySession:
    """One active main-perspective battle deduction session."""

    def __init__(
        self,
        *,
        start_request: dict[str, Any],
        session_id: str | None = None,
        dex: DexRuntime | None = None,
        ncp: NcpEnginePool | None = None,
        index_mgr: ReplayIndexManager | None = None,
    ) -> None:
        self.dex = dex or get_dex_runtime()
        self.ncp = ncp or get_ncp_pool()
        self.index_mgr = index_mgr or get_index_manager()
        self.session_id = session_id or f"rpl_{secrets.token_hex(12)}"
        self.start_request = deepcopy(start_request)

        fmt = start_request.get("format")
        if fmt not in ("single", "double"):
            raise ReplayInputError("format must be 'single' or 'double'", code="unknown_format", field_path="format")
        self.index: FormatReplayIndex = self.index_mgr.get(fmt)

        opts = start_request.get("options") or {}
        self.default_options: dict[str, Any] = {
            "detailLevel": opts.get("detailLevel", "standard"),
            "matchupScope": opts.get("matchupScope", "active"),
            "topKSets": int(opts.get("topKSets", 2)),
            "includeMatchedTeams": bool(opts.get("includeMatchedTeams", False)),
            "matchedTeamsLimit": int(opts.get("matchedTeamsLimit", 5)),
            "localize": opts.get("localize"),
        }

        self.state = ChampionsBattleState(
            fmt=fmt,
            mine_team_raw=start_request.get("mineTeam") or [],
            foe_preview_raw=start_request.get("foePreview") or [],
            foe_known_sets_raw=start_request.get("foeKnownSets") or [],
            initial_leads_raw=start_request.get("initialLeads"),
            dex=self.dex,
            ncp=self.ncp,
        )

        self.revision: int = 0
        self.turn_inputs: list[dict[str, Any]] = []
        self.damage_by_foe: dict[int, list[DamageObservation]] = {m.index: [] for m in self.state.foe_team}
        self.speed_by_foe: dict[int, list[SpeedOrderObservation]] = {m.index: [] for m in self.state.foe_team}
        self.hp_clues_by_foe: dict[int, list[HpClueObservation]] = {m.index: [] for m in self.state.foe_team}
        self.inferences: dict[int, FoeInferenceReport] = {}
        self._foe_infer_sig: dict[int, tuple[Any, ...]] = {}
        self._damage_obs_cache: dict[Any, Any] = {}
        self.all_deductions: list[DeductionNote] = []
        self.timeline_entries: list[dict[str, Any]] = []
        self.key_turning_points: list[dict[str, Any]] = []
        self.last_turn_digest: str | None = None
        self.last_turn_response: dict[str, Any] | None = None
        self.last_team_priors: dict[str, Any] = {}
        self.last_per_foe_priors: dict[int, dict[str, Any]] = {}
        self.last_turn_action_summary: TurnActionSummary | None = None
        self.last_showdown_verification: dict[int, dict[str, Any]] = {}
        self.showdown_contradicted_sigs: dict[int, set[tuple[Any, ...]]] = {m.index: set() for m in self.state.foe_team}
        self.showdown_verified_sigs: dict[int, set[tuple[Any, ...]]] = {m.index: set() for m in self.state.foe_team}

        # Compute initial (revision=0) inference spaces and preview-conditioned team priors.
        self._recompute_all_foes()

    def environment_watermark(self) -> dict[str, Any]:
        ident = self.ncp.engine_identity()
        return {
            "season": self.index.season,
            "rule": self.index.rule,
            "format": self.index.format,
            "asOf": self.index.as_of,
            "sourceFingerprints": dict(self.index.source_fingerprints),
            "calcEngineDigest": self.ncp.engine_digest(),
            "engine": str(ident.get("engine") or self.ncp.backend),
        }

    def _effective_opts(self, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        ov = overrides or {}
        out = dict(self.default_options)
        for k in ("detailLevel", "matchupScope", "topKSets", "includeMatchedTeams", "matchedTeamsLimit", "localize"):
            if ov.get(k) is not None:
                out[k] = ov[k]
        return out

    def _recompute_all_foes(self) -> None:
        field_snap = self.state._field_snapshot()
        foe_side = field_snap.get("foeSide") or {}
        field_speed_sig = (
            field_snap.get("weather", ""),
            field_snap.get("terrain", ""),
            bool(foe_side.get("tailwind", False)),
            bool(foe_side.get("swamp", False)),
        )
        foe_mega_used = self.state.mega_used["foe"]
        for foe in self.state.foe_team:
            sig = (
                foe.battle_form,
                foe.nature,
                foe.confirmed_item,
                foe.item_consumed,
                foe.item_knocked_off,
                foe.item_swapped,
                foe.confirmed_ability,
                tuple(sorted(foe.excluded_items)),
                tuple(sorted(foe.excluded_abilities)),
                foe.status,
                foe.ability_on,
                int(foe.boosts.get("spe", 0)),
                len(self.damage_by_foe[foe.index]),
                len(self.speed_by_foe[foe.index]),
                len(self.hp_clues_by_foe[foe.index]),
                foe_mega_used,
                field_speed_sig,
            )
            if self._foe_infer_sig.get(foe.index) == sig and foe.index in self.inferences:
                continue
            self.inferences[foe.index] = infer_foe_member(
                foe=foe,
                mine_team=self.state.mine_team,
                damage_obs=self.damage_by_foe[foe.index],
                speed_obs=self.speed_by_foe[foe.index],
                hp_clues=self.hp_clues_by_foe[foe.index],
                field_state=field_snap,
                foe_mega_used=foe_mega_used,
                index=self.index,
                dex=self.dex,
                ncp=self.ncp,
                obs_cache=self._damage_obs_cache,
            )
            self._foe_infer_sig[foe.index] = sig

    def _build_localized_map(self, lang: str | None) -> dict[str, str] | None:
        if not lang or lang == "en":
            return None
        names: dict[str, str] = {}
        for m in (*self.state.mine_team, *self.state.foe_team):
            for sp in (m.registered_species, m.base_species, m.battle_form):
                if sp:
                    names[sp] = self.dex.display_name("pokemon", sp, lang)
            for it in (m.item, m.confirmed_item, *m.excluded_items):
                if it:
                    names[it] = self.dex.display_name("item", it, lang)
            for ab in (m.ability, m.confirmed_ability, *m.excluded_abilities):
                if ab:
                    names[ab] = self.dex.display_name("ability", ab, lang)
            for mv in (*m.moves, *m.revealed_moves):
                if mv:
                    names[mv] = self.dex.display_name("move", mv, lang)
            if m.nature:
                names[m.nature] = self.dex.display_name("nature", m.nature, lang)
        for fp in self.last_per_foe_priors.values():
            for rep in fp.get("representativeSets") or []:
                if rep.get("battleForm"):
                    names[rep["battleForm"]] = self.dex.display_name("pokemon", rep["battleForm"], lang)
                if rep.get("item"):
                    names[rep["item"]] = self.dex.display_name("item", rep["item"], lang)
                if rep.get("ability"):
                    names[rep["ability"]] = self.dex.display_name("ability", rep["ability"], lang)
                if rep.get("nature"):
                    names[rep["nature"]] = self.dex.display_name("nature", rep["nature"], lang)
                for mv in rep.get("moves") or []:
                    names[mv] = self.dex.display_name("move", mv, lang)
        return names

    def _assemble_foe_analysis(self, *, detail_level: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for foe in self.state.foe_team:
            inf = self.inferences[foe.index]
            pri = self.last_per_foe_priors.get(foe.index) or {}
            entry: dict[str, Any] = {
                "foeIndex": foe.index,
                "species": foe.registered_species,
                "battleForm": foe.battle_form,
                "activeSlot": foe.active_slot,
                "brought": foe.brought,
                "fainted": foe.fainted,
                "hp": foe.hp_reading.to_dict(),
                "exposed": {
                    "item": foe.confirmed_item,
                    "itemConsumed": foe.item_consumed,
                    "itemKnockedOff": foe.item_knocked_off,
                    "itemSwapped": foe.item_swapped,
                    "ability": foe.confirmed_ability,
                    "moves": list(foe.revealed_moves),
                    "megaEvolved": foe.mega_evolved,
                    "excludedItems": sorted(foe.excluded_items),
                    "excludedAbilities": sorted(foe.excluded_abilities),
                },
                "inference": inf.to_dict(detail_level=detail_level),
                "realTeamPosterior": pri.get("realTeamPosterior"),
                "ladderPosterior": pri.get("ladderPosterior"),
                "representativeSets": pri.get("representativeSets", []),
            }
            sd_ver = self.last_showdown_verification.get(foe.index)
            if sd_ver is not None:
                entry["showdownVerification"] = sd_ver
            if detail_level == "compact":
                # Keep ladder posterior slim in compact mode.
                lp = entry["ladderPosterior"]
                if isinstance(lp, dict):
                    entry["ladderPosterior"] = {
                        "available": lp.get("available"),
                        "rank": lp.get("rank"),
                        "items": (lp.get("items") or [])[:4],
                        "abilities": (lp.get("abilities") or [])[:3],
                        "natures": (lp.get("natures") or [])[:4],
                        "unseenMoves": (lp.get("unseenMoves") or [])[:4],
                    }
            rows.append(entry)
        return rows

    def _build_response(
        self,
        *,
        opts: dict[str, Any],
        turn_delta: dict[str, Any] | None,
        deductions: list[DeductionNote],
        warnings: list[str],
        expires_at: str | None = None,
        run_showdown_verify: bool = False,
        turn_summary: TurnActionSummary | None = None,
    ) -> dict[str, Any]:
        detail_level = opts["detailLevel"]
        self.last_team_priors, self.last_per_foe_priors = estimate_team_and_member_priors(
            foe_team=self.state.foe_team,
            inferences=self.inferences,
            foe_mega_used=self.state.mega_used["foe"],
            index=self.index,
            dex=self.dex,
            top_k_sets=int(opts["topKSets"]),
            include_matched_teams=bool(opts["includeMatchedTeams"]),
            matched_teams_limit=int(opts["matchedTeamsLimit"]),
            detail_level=detail_level,
            showdown_penalties=self.showdown_contradicted_sigs,
            showdown_verified=self.showdown_verified_sigs,
        )
        eff_deductions = list(deductions)
        if run_showdown_verify and turn_summary is not None and self.ncp.backend == "showdown":
            sd_notes, sd_summaries, new_contra, new_ok = verify_turn_candidates(
                state=self.state,
                summary=turn_summary,
                per_foe_priors=self.last_per_foe_priors,
                ncp=self.ncp,
            )
            if sd_summaries:
                self.last_showdown_verification.update(sd_summaries)
            if sd_notes:
                eff_deductions.extend(sd_notes)
                self.all_deductions.extend(sd_notes)
            priors_changed = False
            for f_idx, sigs in new_ok.items():
                target_ok = self.showdown_verified_sigs.setdefault(f_idx, set())
                if not sigs.issubset(target_ok):
                    target_ok.update(sigs)
                    priors_changed = True
            for f_idx, sigs in new_contra.items():
                target_pen = self.showdown_contradicted_sigs.setdefault(f_idx, set())
                if not sigs.issubset(target_pen):
                    target_pen.update(sigs)
                    # Contradiction takes precedence if a set passed an earlier turn but failed a later turn
                    self.showdown_verified_sigs.get(f_idx, set()).difference_update(sigs)
                    priors_changed = True
            if priors_changed:
                # Re-normalize team & member posteriors immediately so candidateSets, item/ability/nature
                # probabilities, matchedTeams, and matchup sets all reflect the new Showdown evidence!
                self.last_team_priors, self.last_per_foe_priors = estimate_team_and_member_priors(
                    foe_team=self.state.foe_team,
                    inferences=self.inferences,
                    foe_mega_used=self.state.mega_used["foe"],
                    index=self.index,
                    dex=self.dex,
                    top_k_sets=int(opts["topKSets"]),
                    include_matched_teams=bool(opts["includeMatchedTeams"]),
                    matched_teams_limit=int(opts["matchedTeamsLimit"]),
                    detail_level=detail_level,
                    showdown_penalties=self.showdown_contradicted_sigs,
                    showdown_verified=self.showdown_verified_sigs,
                )
        matchups = compute_matchup_matrix(
            state=self.state,
            per_foe_priors=self.last_per_foe_priors,
            inferences=self.inferences,
            scope=opts["matchupScope"],
            top_k_sets=int(opts["topKSets"]),
            detail_level=detail_level,
            dex=self.dex,
            ncp=self.ncp,
        )
        resp: dict[str, Any] = {
            "schema": "quark_drive_replay_turn.v1",
            "session": {
                "sessionId": self.session_id,
                "revision": self.revision,
                "turn": self.state.turn,
                "ended": self.state.ended,
                "detailLevel": detail_level,
                "expiresAt": expires_at,
            },
            "environment": self.environment_watermark(),
            "battleState": self.state.to_public_dict(),
            "foeAnalysis": self._assemble_foe_analysis(detail_level=detail_level),
            "teamPriors": self.last_team_priors,
            "matchups": matchups,
            "deductions": [d.to_dict() for d in eff_deductions],
            "warnings": warnings,
        }
        if turn_delta is not None:
            resp["turnDelta"] = turn_delta
        loc = self._build_localized_map(opts.get("localize"))
        if loc is not None:
            resp["localizedNames"] = loc
        return resp

    def initial_response(self, *, expires_at: str | None = None) -> dict[str, Any]:
        opts = self._effective_opts()
        # At Turn 0 before leads are sent out, if matchupScope is active and no leads exist, skip empty matrix gracefully.
        return self._build_response(
            opts=opts,
            turn_delta={"turn": 0, "phase": "team_preview", "newlyRevealed": {}},
            deductions=[],
            warnings=[],
            expires_at=expires_at,
        )

    def step_turn(
        self,
        body: dict[str, Any],
        *,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        if self.state.ended:
            raise ReplayInputError("session has already ended", code="session_ended", field_path="sessionId")
        expected = body.get("expectedRevision")
        if type(expected) is not int or expected < 0:
            raise ReplayInputError("expectedRevision must be a non-negative integer", field_path="expectedRevision")

        req_hash = _req_digest({
            "turn": body.get("turn"),
            "events": body.get("events"),
            "protocolLines": body.get("protocolLines"),
            "endOfTurnHud": body.get("endOfTurnHud"),
        })
        # Idempotent retry of the immediately preceding committed turn.
        if expected == self.revision - 1 and self.last_turn_digest == req_hash and self.last_turn_response is not None:
            return deepcopy(self.last_turn_response)
        if expected != self.revision:
            raise ReplayInputError(
                f"revision conflict: expected {expected}, current is {self.revision}",
                code="revision_conflict",
                field_path="expectedRevision",
            )

        turn = body.get("turn")
        if type(turn) is not int or turn < 0:
            raise ReplayInputError("turn must be a non-negative integer", field_path="turn")

        raw_events = body.get("events")
        raw_lines = body.get("protocolLines")
        if raw_events is not None and raw_lines is not None:
            raise ReplayInputError("provide either events or protocolLines, not both", field_path="events")
        if raw_events is None and raw_lines is None:
            raise ReplayInputError("either events or protocolLines is required", field_path="events")

        adapter_warnings: list[str] = []
        if raw_lines is not None:
            events, unparsed = parse_showdown_lines(raw_lines, perspective="p1", turn=turn)
            for line in unparsed:
                adapter_warnings.append(f"unparsed protocol line: {line}")
        else:
            events = raw_events

        hud = body.get("endOfTurnHud")
        bundle: TurnEvidenceBundle = self.state.apply_turn(turn=turn, events=events, end_of_turn_hud=hud)
        all_warnings = adapter_warnings + bundle.warnings

        # Accumulate evidence per foe member
        for dob in bundle.damage_observations:
            self.damage_by_foe[dob.foe_index].append(dob)
        for sob in bundle.speed_observations:
            foe_idx = sob.faster_index if sob.faster_side == "foe" else sob.slower_index
            self.speed_by_foe[foe_idx].append(sob)
        for hcl in bundle.hp_clues:
            self.hp_clues_by_foe[hcl.foe_index].append(hcl)

        self.all_deductions.extend(bundle.deductions)
        self.last_turn_action_summary = bundle.turn_action_summary
        self._recompute_all_foes()

        self.revision += 1
        self.turn_inputs.append({
            "turn": turn,
            **({"events": deepcopy(raw_events)} if raw_events is not None else {"protocolLines": list(raw_lines)}),
            **({"endOfTurnHud": deepcopy(hud)} if hud is not None else {}),
        })

        turn_delta = {
            "turn": turn,
            "revealedItems": bundle.revealed_foe_items,
            "revealedAbilities": bundle.revealed_foe_abilities,
            "revealedMoves": bundle.revealed_foe_moves,
            "revealedMegas": bundle.revealed_foe_megas,
            "newDamageObservations": len(bundle.damage_observations),
            "newSpeedObservations": len(bundle.speed_observations),
            "newHpClues": len(bundle.hp_clues),
        }

        opts = self._effective_opts(body)
        resp = self._build_response(
            opts=opts,
            turn_delta=turn_delta,
            deductions=bundle.deductions,
            warnings=all_warnings,
            expires_at=expires_at,
            run_showdown_verify=True,
            turn_summary=bundle.turn_action_summary,
        )

        resp_deductions = resp.get("deductions") or []
        self.timeline_entries.append({
            "turn": turn,
            "revision": self.revision,
            "delta": turn_delta,
            "deductionCount": len(resp_deductions),
            "highlights": [d["summary"] for d in resp_deductions[:8]],
            "warningsCount": len(all_warnings),
        })

        # Track key turning points automatically for post-match summary / optional LLM review.
        if (
            bundle.revealed_foe_megas
            or bundle.revealed_foe_items
            or bundle.speed_observations
            or any(ev.get("type") == "faint" for ev in events)
        ):
            self.key_turning_points.append({
                "turn": turn,
                "events": [d["summary"] for d in resp_deductions if d.get("ruleId") in (
                    "unique_mega_used", "item_revealed", "mega_animation_order",
                    "entry_ability_order", "move_action_order", "residual_order",
                    "choice_lock_excluded", "assault_vest_excluded", "showdown_candidate_eliminated",
                )][:6],
                "faints": [
                    {"side": ev["side"], "slot": ev["slot"]}
                    for ev in events if ev.get("type") == "faint"
                ],
            })

        self.last_turn_digest = req_hash
        self.last_turn_response = deepcopy(resp)
        return resp

    def simulate(self, body: dict[str, Any]) -> dict[str, Any]:
        """Run a non-mutating 1..4 turn What-If simulation in Pokémon Showdown Champions from current state."""
        if not isinstance(body, dict):
            raise ReplayInputError("simulate request must be a JSON object")

        raw_steps = body.get("steps")
        if raw_steps is None:
            if body.get("mineActions") is None and body.get("foeActions") is None:
                raise ReplayInputError("either steps or mineActions/foeActions is required", field_path="steps")
            raw_steps = [{
                "mineActions": body.get("mineActions") or [],
                "foeActions": body.get("foeActions") or [],
                "mineReplacements": body.get("mineReplacements") or [],
                "foeReplacements": body.get("foeReplacements") or [],
            }]
        if not isinstance(raw_steps, list) or not (1 <= len(raw_steps) <= 4):
            raise ReplayInputError("steps must contain between 1 and 4 turns", field_path="steps")

        roll_mode = str(body.get("rollMode") or "min_mid_max")
        if roll_mode not in ("min_mid_max", "min", "mid", "max", "fixed", "all16"):
            raise ReplayInputError(f"invalid rollMode: {roll_mode}", field_path="rollMode")
        roll_index = int(body.get("rollIndex", 8))
        if not (0 <= roll_index <= 15):
            raise ReplayInputError("rollIndex must be between 0 and 15", field_path="rollIndex")
        force_hit = bool(body.get("forceHit", True))
        force_crit = body.get("forceCrit")
        if force_crit is not None:
            force_crit = bool(force_crit)
        parse_events = bool(body.get("parseEvents", True))
        foe_rank = max(1, min(5, int(body.get("foeVariantRank", 1))))

        # Ensure priors are populated even if simulate() is called immediately after start.
        if not self.last_per_foe_priors:
            self.last_team_priors, self.last_per_foe_priors = estimate_team_and_member_priors(
                foe_team=self.state.foe_team,
                inferences=self.inferences,
                foe_mega_used=self.state.mega_used["foe"],
                index=self.index,
                dex=self.dex,
                top_k_sets=max(foe_rank, int(self.default_options["topKSets"])),
                include_matched_teams=False,
                matched_teams_limit=0,
                detail_level="standard",
            )

        # Resolve per-foe hydrated sets from inferred representativeSets + optional user overrides.
        foe_set_by_index: dict[int, dict[str, Any]] = {}
        for foe in self.state.foe_team:
            reps = (self.last_per_foe_priors.get(foe.index) or {}).get("representativeSets") or []
            if reps:
                chosen = reps[min(foe_rank - 1, len(reps) - 1)]
                foe_set_by_index[foe.index] = deepcopy(chosen)
            else:
                foe_set_by_index[foe.index] = {}

        overrides = body.get("foeSetOverrides")
        warnings: list[str] = []
        if isinstance(overrides, dict):
            for key, ov in overrides.items():
                if not isinstance(ov, dict):
                    continue
                target_idx: int | None = None
                if isinstance(key, int) or (isinstance(key, str) and key.isdigit()):
                    idx_i = int(key)
                    if 0 <= idx_i < len(self.state.foe_team):
                        target_idx = idx_i
                else:
                    cand_sp = self.dex.canonical_name("pokemon", str(key))
                    for foe in self.state.foe_team:
                        if foe.registered_species == cand_sp or foe.battle_form == cand_sp or foe.base_species == cand_sp:
                            target_idx = foe.index
                            break
                if target_idx is not None:
                    foe_set_by_index.setdefault(target_idx, {}).update(ov)
                else:
                    warnings.append(f"ignored unknown foeSetOverrides key: {key}")
        elif isinstance(overrides, list):
            for ov in overrides:
                if not isinstance(ov, dict):
                    continue
                target_idx = ov.get("foeIndex")
                if target_idx is None and ov.get("species"):
                    cand_sp = self.dex.canonical_name("pokemon", str(ov["species"]))
                    for foe in self.state.foe_team:
                        if foe.registered_species == cand_sp or foe.battle_form == cand_sp or foe.base_species == cand_sp:
                            target_idx = foe.index
                            break
                if isinstance(target_idx, int) and 0 <= target_idx < len(self.state.foe_team):
                    foe_set_by_index.setdefault(target_idx, {}).update(ov)
                else:
                    warnings.append(f"ignored unmatched foeSetOverrides entry: {ov}")

        sd_state = self.state.export_showdown_state(foe_set_by_index=foe_set_by_index)

        # Normalize actions and make sure explicitly requested What-If moves exist on hydrated move slots.
        def _norm_action(act: Any, side_team: list[dict[str, Any]], slot_idx: int) -> dict[str, Any]:
            if not isinstance(act, dict):
                return {"kind": "pass"}
            kind = str(act.get("kind") or ("move" if act.get("move") else ("switch" if act.get("switchTo") else "pass")))
            if kind == "move" and act.get("move"):
                mv_name = self.dex.canonical_name("move", str(act["move"]))
                if slot_idx < len(side_team):
                    existing = list(side_team[slot_idx].get("moves") or [])
                    if mv_name not in existing:
                        side_team[slot_idx]["moves"] = [mv_name, *existing][:4]
                out_act: dict[str, Any] = {"kind": "move", "move": mv_name}
                if act.get("target") is not None:
                    out_act["target"] = int(act["target"])
                if act.get("mega"):
                    out_act["mega"] = True
                return out_act
            if kind == "switch" and (act.get("switchTo") or act.get("species")):
                sp_canon = self.dex.canonical_name("pokemon", str(act.get("switchTo") or act.get("species")))
                return {"kind": "switch", "switchTo": sp_canon, "species": sp_canon}
            return {"kind": "pass"}

        norm_steps: list[dict[str, Any]] = []
        for s_pos, step in enumerate(raw_steps):
            if not isinstance(step, dict):
                raise ReplayInputError(f"steps[{s_pos}] must be an object", field_path=f"steps[{s_pos}]")
            m_acts = [
                _norm_action(a, sd_state["p1Team"], i)
                for i, a in enumerate(step.get("mineActions") or [])
            ]
            f_acts = [
                _norm_action(a, sd_state["p2Team"], i)
                for i, a in enumerate(step.get("foeActions") or [])
            ]
            # Also ensure moves referenced in later steps (e.g. after switching) can be found on team members.
            m_reps = [self.dex.canonical_name("pokemon", str(sp)) for sp in (step.get("mineReplacements") or [])]
            f_reps = [self.dex.canonical_name("pokemon", str(sp)) for sp in (step.get("foeReplacements") or [])]
            norm_steps.append({
                "mineActions": m_acts,
                "foeActions": f_acts,
                "mineReplacements": m_reps,
                "foeReplacements": f_reps,
            })

        sim_payload: dict[str, Any] = {
            "state": sd_state,
            "steps": norm_steps,
            "rollMode": roll_mode,
            "rollIndex": roll_index,
            "forceHit": force_hit,
        }
        if force_crit is not None:
            sim_payload["forceCrit"] = force_crit

        raw_sim = self.ncp.simulate_turn(sim_payload)
        if not raw_sim.get("ok"):
            raise ReplayInputError(str(raw_sim.get("error") or "Showdown simulation failed"), code="simulation_failed")

        branches = raw_sim.get("branches") or []
        if parse_events:
            for br in branches:
                for st in br.get("steps") or []:
                    evs, _ = parse_showdown_lines(st.get("log") or [], perspective="p1", turn=int(st.get("turn") or 1))
                    st["events"] = evs

        # Build cross-branch HP/KO envelope summary for quick tactical reading.
        def _side_envelope(side_key: str) -> list[dict[str, Any]]:
            if not branches:
                return []
            first_mons = ((branches[0].get("finalState") or {}).get(side_key) or {}).get("pokemon") or []
            out_mons: list[dict[str, Any]] = []
            for idx, m0 in enumerate(first_mons):
                hps: list[int] = []
                pcts: list[int] = []
                fainted_cnt = 0
                for br in branches:
                    mons = ((br.get("finalState") or {}).get(side_key) or {}).get("pokemon") or []
                    if idx < len(mons):
                        hps.append(int(mons[idx].get("hp", 0)))
                        pcts.append(int(mons[idx].get("percent", 0)))
                        if mons[idx].get("fainted"):
                            fainted_cnt += 1
                out_mons.append({
                    "species": m0.get("species"),
                    "maxHp": m0.get("maxhp"),
                    "minHp": min(hps) if hps else 0,
                    "maxHpRemaining": max(hps) if hps else 0,
                    "minPercent": min(pcts) if pcts else 0,
                    "maxPercent": max(pcts) if pcts else 0,
                    "koRate": round(fainted_cnt / max(1, len(branches)), 4),
                    "active": bool(m0.get("active")),
                })
            return out_mons

        foe_sets_used = [
            {
                "foeIndex": foe.index,
                "species": foe.battle_form,
                "item": (foe_set_by_index.get(foe.index) or {}).get("item") or foe.confirmed_item,
                "ability": (foe_set_by_index.get(foe.index) or {}).get("ability") or foe.confirmed_ability,
                "nature": (foe_set_by_index.get(foe.index) or {}).get("nature") or foe.nature,
                "spread": (foe_set_by_index.get(foe.index) or {}).get("spread"),
            }
            for foe in self.state.foe_team
        ]

        return {
            "schema": "quark_drive_replay_simulate.v1",
            "sessionId": self.session_id,
            "baseRevision": self.revision,
            "baseTurn": self.state.turn,
            "environment": self.environment_watermark(),
            "engine": str(raw_sim.get("engine") or "showdown_champions"),
            "rollMode": str(raw_sim.get("rollMode") or roll_mode),
            "foeSetsUsed": foe_sets_used,
            "branches": branches,
            "envelope": {
                "mine": _side_envelope("mine"),
                "foe": _side_envelope("foe"),
            },
            "warnings": warnings,
        }

    def query_state(self, overrides: dict[str, Any] | None = None, *, expires_at: str | None = None) -> dict[str, Any]:
        opts = self._effective_opts(overrides)
        return self._build_response(
            opts=opts,
            turn_delta=None,
            deductions=self.all_deductions[-25:],
            warnings=[],
            expires_at=expires_at,
        )

    def export_snapshot(self) -> dict[str, Any]:
        return {
            "schema": "quark_drive_replay_snapshot.v1",
            "start": deepcopy(self.start_request),
            "turns": deepcopy(self.turn_inputs),
            "environment": self.environment_watermark(),
        }

    @classmethod
    def from_snapshot(
        cls,
        snapshot: dict[str, Any],
        *,
        overrides: dict[str, Any] | None = None,
        collect_timeline: bool = False,
        dex: DexRuntime | None = None,
        ncp: NcpEnginePool | None = None,
        index_mgr: ReplayIndexManager | None = None,
    ) -> tuple["ReplaySession", dict[str, Any], list[dict[str, Any]] | None, list[str]]:
        if not isinstance(snapshot, dict) or snapshot.get("schema") != "quark_drive_replay_snapshot.v1":
            raise ReplayInputError("invalid portable replay snapshot schema", field_path="snapshot.schema")
        sess = cls(
            start_request=snapshot["start"],
            dex=dex,
            ncp=ncp,
            index_mgr=index_mgr,
        )
        warnings: list[str] = []
        orig_env = snapshot.get("environment") or {}
        cur_env = sess.environment_watermark()
        if orig_env.get("rule") and orig_env["rule"] != cur_env["rule"]:
            warnings.append(f"snapshot was recorded under rule {orig_env['rule']}, replayed under current rule {cur_env['rule']}")
        if orig_env.get("calcEngineDigest") and orig_env["calcEngineDigest"] != cur_env["calcEngineDigest"]:
            warnings.append("calcEngineDigest changed since snapshot export; results were freshly recomputed")

        timeline: list[dict[str, Any]] = []
        if collect_timeline:
            timeline.append(sess.initial_response())
        latest = sess.initial_response()
        for t_rec in snapshot.get("turns") or []:
            body = {
                "expectedRevision": sess.revision,
                "turn": t_rec["turn"],
                **({"events": t_rec["events"]} if "events" in t_rec else {}),
                **({"protocolLines": t_rec["protocolLines"]} if "protocolLines" in t_rec else {}),
                **({"endOfTurnHud": t_rec["endOfTurnHud"]} if "endOfTurnHud" in t_rec else {}),
                **(overrides or {}),
            }
            latest = sess.step_turn(body)
            if collect_timeline:
                timeline.append(latest)
        return sess, latest, (timeline if collect_timeline else None), warnings

    def finish(
        self,
        *,
        winner: str = "unknown",
        reason: str | None = None,
        detail_level: str | None = None,
        localize: str | None = None,
        llm_review: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.state.ended = True
        self.state.winner = winner
        opts = self._effective_opts({"detailLevel": detail_level, "localize": localize})
        # Refresh final priors with matched teams included for post-match summary.
        self.last_team_priors, self.last_per_foe_priors = estimate_team_and_member_priors(
            foe_team=self.state.foe_team,
            inferences=self.inferences,
            foe_mega_used=self.state.mega_used["foe"],
            index=self.index,
            dex=self.dex,
            top_k_sets=int(opts["topKSets"]),
            include_matched_teams=True,
            matched_teams_limit=int(opts["matchedTeamsLimit"]),
            detail_level=opts["detailLevel"],
        )
        out: dict[str, Any] = {
            "schema": "quark_drive_replay_summary.v1",
            "sessionId": self.session_id,
            "revision": self.revision,
            "winner": winner,
            "reason": reason,
            "environment": self.environment_watermark(),
            "timeline": deepcopy(self.timeline_entries),
            "foeFinalAnalysis": self._assemble_foe_analysis(detail_level=opts["detailLevel"]),
            "teamPriors": self.last_team_priors,
            "keyTurningPoints": deepcopy(self.key_turning_points),
            "llmReview": llm_review or {"status": "omitted", "content": None, "errorCode": None, "model": None},
            "warnings": [],
        }
        loc = self._build_localized_map(opts.get("localize"))
        if loc is not None:
            out["localizedNames"] = loc
        return out
