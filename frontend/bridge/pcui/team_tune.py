"""Shared request boundary for the authoritative team ``tune`` operator.

Both runtimes accept the same small, path-free body, materialize controlled temporary JSON files,
and invoke the team skill through its public ``session`` command.  The public bridge adds quota and
concurrency around this function; the local bridge keeps the full operator available without those
multi-user controls.
"""
from __future__ import annotations

import json
import sys
from typing import Any, Callable

from .paths import SKILLS_ROOT

TUNE_TEAM_MAX = 6
TUNE_BENCHMARK_MAX = 12
TUNE_FRONTIER_TOP_K_MAX = 30
TUNE_FRONTIER_OPPONENTS_MAX = 12
TUNE_FRONTIER_FIELD_POOL_MAX_OPPS = 30
TUNE_FRONTIER_SCENARIOS_MAX = 4
TUNE_TIMEOUT = 120.0


def _field_pool_mod():
    scripts = str(SKILLS_ROOT / "pokemon-champions-team/scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import field_pool
    return field_pool


class TuneInputError(ValueError):
    """Client-fixable tune request error."""


def _extract_session_result(output: Any, fallback_error: str) -> dict[str, Any]:
    """Read session entry result even when rc != 0 so skill bad_input/unknown_format map to 400."""
    entry = output[0] if isinstance(output, list) and output else None
    raw_result = entry.get("result") if isinstance(entry, dict) else None
    if (isinstance(entry, dict) and entry.get("rc") == 0
            and isinstance(raw_result, dict)
            and raw_result.get("ok") is not False
            and "error" not in raw_result):
        return raw_result
    err_obj = (
        raw_result.get("error")
        if isinstance(raw_result, dict) and isinstance(raw_result.get("error"), dict)
        else None
    )
    err_code = err_obj.get("code") if err_obj else None
    err_msg = err_obj.get("message") if err_obj else None
    message = err_msg or (entry.get("stderr") if isinstance(entry, dict) else None) or fallback_error
    if err_code in ("bad_input", "unknown_format"):
        raise TuneInputError(str(message))
    raise RuntimeError(str(message))


def _validated_body(body: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not isinstance(body, dict):
        raise TuneInputError("request body must be an object")
    team = body.get("team")
    benchmarks = body.get("benchmarks")
    if not isinstance(team, dict):
        raise TuneInputError("team must be an object")
    members = team.get("pokemon")
    if not isinstance(members, list) or not 1 <= len(members) <= TUNE_TEAM_MAX:
        raise TuneInputError(f"team.pokemon must contain 1 to {TUNE_TEAM_MAX} members")
    if not all(isinstance(member, dict) for member in members):
        raise TuneInputError("every team member must be an object")
    if not isinstance(benchmarks, list) or not 1 <= len(benchmarks) <= TUNE_BENCHMARK_MAX:
        raise TuneInputError(
            f"benchmarks must contain 1 to {TUNE_BENCHMARK_MAX} entries")
    if not all(isinstance(benchmark, dict) for benchmark in benchmarks):
        raise TuneInputError("every benchmark must be an object")
    return team, benchmarks


def run_team_tune(pool: Any, body: Any,
                  workload_fn: Callable[[int], None] | None = None) -> dict[str, Any]:
    team, benchmarks = _validated_body(body)
    # Public callers are charged only after the cheap shape gate and before any subprocess work.
    if workload_fn is not None:
        workload_fn(len(benchmarks))
    spec_json = json.dumps(
        [{"op": "tune", "file": team, "context": {"benchmarks": benchmarks}}],
        ensure_ascii=False, separators=(",", ":"),
    )
    output = pool.request_json("team", ["session", "--spec", "-"], spec_json, TUNE_TIMEOUT)
    return _extract_session_result(output, "tune session failed")


def _validated_frontier_body(body: Any) -> tuple[dict[str, Any], int]:
    """Bound a path-free 66-SP frontier request and price it; the skill owns every semantic check.

    Only what this boundary itself consumes is checked here: sizes that cap the work and the fields
    that set the workload price.  Conditions, probability, KO tier, member and speed anchor are
    validated by the skill, whose ``bad_input`` comes back as :class:`TuneInputError` (HTTP 400,
    quota refunded by the caller).
    """
    if not isinstance(body, dict):
        raise TuneInputError("request body must be an object")
    team = body.get("team")
    if not isinstance(team, dict):
        raise TuneInputError("team must be an object")
    members = team.get("pokemon")
    if not isinstance(members, list) or not 1 <= len(members) <= TUNE_TEAM_MAX:
        raise TuneInputError(f"team.pokemon must contain 1 to {TUNE_TEAM_MAX} members")

    opponents = body.get("opponents")
    field_pool_raw = body.get("fieldPool")
    if field_pool_raw is None:
        field_pool_raw = body.get("fieldPoolText")
    top_k = body.get("topK")
    fmt_battle = body.get("format") or team.get("format") or "double"
    if opponents is not None and field_pool_raw is not None:
        raise TuneInputError("cannot specify both opponents and fieldPool")
    fp_bucket = None
    fp_opp_count = 0
    if field_pool_raw is not None:
        try:
            fp_mod = _field_pool_mod()
            fp_bucket = fp_mod.normalize_bucket(field_pool_raw, fmt_battle)
            fp_opps = fp_mod.bucket_to_frontier_opponents(
                fp_bucket,
                max_opps=TUNE_FRONTIER_FIELD_POOL_MAX_OPPS,
                count_ots_distinct=True,
            )
            fp_opp_count = len(fp_opps)
        except ValueError as exc:
            raise TuneInputError(str(exc)) from None
        if fp_opp_count < 1:
            raise TuneInputError("fieldPool must resolve to at least 1 opponent")
    elif opponents is not None:
        if not isinstance(opponents, list) or not 1 <= len(opponents) <= TUNE_FRONTIER_OPPONENTS_MAX:
            raise TuneInputError(f"opponents must contain 1 to {TUNE_FRONTIER_OPPONENTS_MAX} members")
    else:
        if top_k is None:
            top_k = 15
        if type(top_k) is not int or not 1 <= top_k <= TUNE_FRONTIER_TOP_K_MAX:
            raise TuneInputError(f"topK must be an integer between 1 and {TUNE_FRONTIER_TOP_K_MAX}")
    scenarios = body.get("scenarios")
    if scenarios is not None and (not isinstance(scenarios, list) or len(scenarios) > TUNE_FRONTIER_SCENARIOS_MAX):
        raise TuneInputError(f"scenarios accepts at most {TUNE_FRONTIER_SCENARIOS_MAX} entries")
    include_multi = body.get("includeMultiScenarios", False)
    include_natures = body.get("includeNatureBranches", False)
    if type(include_multi) is not bool or type(include_natures) is not bool:
        raise TuneInputError("includeMultiScenarios and includeNatureBranches must be booleans")

    spec: dict[str, Any] = {
        "team": {k: v for k, v in team.items() if k != "provenance"},
        "format": fmt_battle,
        "ko_tier": body.get("koTier", "ohko"),
        "survive_hits": body.get("surviveHits", 1),
        "probability": body.get("probability", "guaranteed"),
        "include_multi_scenarios": include_multi,
        "include_nature_branches": include_natures,
    }
    optional = {"member": body.get("member"),
                "opponents": opponents,
                "field_pool": fp_bucket,
                "top_k": None if (opponents is not None or fp_bucket is not None) else top_k,
                "conditions": body.get("conditions"), "speed_anchor": body.get("speedAnchor"),
                "scenarios": scenarios or None, "preset": body.get("preset")}
    spec.update({key: value for key, value in optional.items() if value is not None})

    # Workload units scale monotonically with pool depth, extra scenarios, and nature branches
    # (protective pricing pending target-host capacity measurement per frontend/design.md §9.1).
    pool_units = (
        2 if (fp_bucket is not None and fp_opp_count > 15)
        else (2 if (opponents is None and fp_bucket is None and (top_k or 0) > 15) else 1)
    )
    scenario_units = len(scenarios or []) + (1 if include_multi else 0)
    nature_units = 2 * pool_units if include_natures else 0
    return spec, pool_units + 1 + scenario_units + nature_units


def run_team_tune_frontier(pool: Any, body: Any,
                           workload_fn: Callable[[int], None] | None = None) -> dict[str, Any]:
    spec, cost = _validated_frontier_body(body)
    if workload_fn is not None:
        workload_fn(cost)
    spec_json = json.dumps(
        [{"op": "tune", "file": spec, "frontier": True}],
        ensure_ascii=False, separators=(",", ":"),
    )
    output = pool.request_json("team", ["session", "--spec", "-"], spec_json, TUNE_TIMEOUT)
    return _extract_session_result(output, "tune frontier session failed")
