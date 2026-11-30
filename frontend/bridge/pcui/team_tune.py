"""Shared request boundary for the authoritative team ``tune`` operator.

Both runtimes accept the same small, path-free body, materialize controlled temporary JSON files,
and invoke the team skill through its public ``session`` command.  The public bridge adds quota and
concurrency around this function; the local bridge keeps the full operator available without those
multi-user controls.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any, Callable

TUNE_TEAM_MAX = 6
TUNE_BENCHMARK_MAX = 12
TUNE_FRONTIER_TOP_K_MAX = 30
TUNE_FRONTIER_OPPONENTS_MAX = 12
TUNE_FRONTIER_SCENARIOS_MAX = 4
TUNE_TIMEOUT = 120.0
_FRONTIER_PROBS = frozenset({"guaranteed", "near_guaranteed", "likely", "three_quarters", "half", "any"})
_FRONTIER_KO_TIERS = frozenset({"ohko", "2hko"})
_FRONTIER_CONDITION_KEYS = frozenset({
    "weather", "terrain",
    "tailwind", "opponent_tailwind",
    "trick_room", "trickroom",
    "screens", "my_screens", "opponent_screens",
    "stealth_rock", "my_stealth_rock", "opponent_stealth_rock",
    "spikes", "my_spikes", "opponent_spikes",
})
_WEATHER_VALUES = frozenset({
    "rain", "sun", "sand", "sandstorm", "snow", "hail",
    "harsh sun", "heavy rain", "strong winds",
})
_TERRAIN_VALUES = frozenset({"electric", "grassy", "psychic", "misty"})
_SCREEN_VALUES = frozenset({"reflect", "light_screen", "aurora_veil"})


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


def _check_bool_cond(conds: dict[str, Any], key: str, path: str) -> bool:
    val = conds.get(key)
    if val is None:
        return False
    if type(val) is not bool:
        raise TuneInputError(f"{path}.{key} must be a boolean")
    return val


def _check_screen_cond(conds: dict[str, Any], key: str, path: str) -> None:
    val = conds.get(key)
    if val is None or type(val) is bool:
        return
    if isinstance(val, str):
        norm = val.strip().lower().replace("-", "_").replace(" ", "_")
        if norm in _SCREEN_VALUES:
            return
    raise TuneInputError(f"{path}.{key} must be a boolean or one of {sorted(_SCREEN_VALUES)}")


def _check_spikes_cond(conds: dict[str, Any], key: str, path: str) -> None:
    val = conds.get(key)
    if val is None or type(val) is bool:
        return
    if type(val) is int and 0 <= val <= 3:
        return
    raise TuneInputError(f"{path}.{key} must be a boolean or integer 0..3")


def _validate_frontier_conditions(raw: Any, fmt: str, *, path: str = "conditions") -> None:
    if raw is None:
        return
    if not isinstance(raw, dict):
        raise TuneInputError(f"{path} must be an object")
    unknown = sorted(set(raw) - _FRONTIER_CONDITION_KEYS)
    if unknown:
        raise TuneInputError(f"{path} has unsupported key(s): {', '.join(unknown)}")
    if "trick_room" in raw and "trickroom" in raw and raw["trick_room"] is not None and raw["trickroom"] is not None:
        if _check_bool_cond(raw, "trick_room", path) != _check_bool_cond(raw, "trickroom", path):
            raise TuneInputError(f"{path}.trick_room and {path}.trickroom disagree")
    for bare, directional in (
        ("screens", "my_screens"),
        ("stealth_rock", "my_stealth_rock"),
        ("spikes", "my_spikes"),
    ):
        if bare in raw and directional in raw and raw[bare] is not None and raw[directional] is not None:
            raise TuneInputError(f"{path} cannot specify both {bare} and {directional}")

    weather_raw = raw.get("weather")
    if weather_raw is not None:
        if not isinstance(weather_raw, str) or not weather_raw.strip():
            raise TuneInputError(f"{path}.weather must be a weather name string or null")
        wkey = weather_raw.strip().lower().replace("_", " ").replace("-", " ")
        if wkey not in _WEATHER_VALUES:
            raise TuneInputError(f"{path}.weather unsupported value: {weather_raw!r}")

    terrain_raw = raw.get("terrain")
    if terrain_raw is not None:
        if not isinstance(terrain_raw, str) or not terrain_raw.strip():
            raise TuneInputError(f"{path}.terrain must be a terrain name string or null")
        tkey = terrain_raw.strip().lower().replace("_", " ").replace("-", " ").removesuffix(" terrain").strip()
        if tkey not in _TERRAIN_VALUES:
            raise TuneInputError(f"{path}.terrain unsupported value: {terrain_raw!r}")

    _check_bool_cond(raw, "trick_room", path)
    _check_bool_cond(raw, "trickroom", path)
    _check_bool_cond(raw, "tailwind", path)
    opp_tw = _check_bool_cond(raw, "opponent_tailwind", path)
    _check_screen_cond(raw, "screens", path)
    _check_screen_cond(raw, "my_screens", path)
    _check_screen_cond(raw, "opponent_screens", path)
    sr = _check_bool_cond(raw, "stealth_rock", path)
    my_sr = _check_bool_cond(raw, "my_stealth_rock", path)
    opp_sr = _check_bool_cond(raw, "opponent_stealth_rock", path)
    _check_spikes_cond(raw, "spikes", path)
    _check_spikes_cond(raw, "my_spikes", path)
    _check_spikes_cond(raw, "opponent_spikes", path)

    if fmt == "single" and opp_tw:
        raise TuneInputError(f"{path}.opponent_tailwind is not supported in single format")
    if fmt == "double" and (sr or my_sr or opp_sr):
        raise TuneInputError(f"{path}.stealth_rock is not supported in double format")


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
    with tempfile.TemporaryDirectory(prefix="pcweb-tune-") as tmp:
        tmp_dir = Path(tmp)
        team_path = tmp_dir / "team.json"
        context_path = tmp_dir / "context.json"
        spec_path = tmp_dir / "session.json"
        team_path.write_text(json.dumps(team, ensure_ascii=False), encoding="utf-8")
        context_path.write_text(
            json.dumps({"benchmarks": benchmarks}, ensure_ascii=False), encoding="utf-8")
        spec_path.write_text(json.dumps([{
            "op": "tune", "file": str(team_path), "context": str(context_path),
        }], ensure_ascii=False), encoding="utf-8")
        output = pool.request_json(
            "team", ["session", str(spec_path)], None, TUNE_TIMEOUT)
    return _extract_session_result(output, "tune session failed")


def _validated_frontier_body(body: Any) -> tuple[dict[str, Any], int]:
    """Validate a path-free 66-SP Pareto frontier request and return (skill_spec, workload_cost)."""
    if not isinstance(body, dict):
        raise TuneInputError("request body must be an object")
    team = body.get("team")
    if not isinstance(team, dict):
        raise TuneInputError("team must be an object")
    members = team.get("pokemon")
    if not isinstance(members, list) or not 1 <= len(members) <= TUNE_TEAM_MAX:
        raise TuneInputError(f"team.pokemon must contain 1 to {TUNE_TEAM_MAX} members")
    if not all(isinstance(member, dict) for member in members):
        raise TuneInputError("every team member must be an object")

    fmt = body.get("format") or team.get("format") or "double"
    if fmt not in ("single", "double"):
        raise TuneInputError("format must be 'single' or 'double'")

    member = body.get("member")
    if member is not None:
        if isinstance(member, bool) or not isinstance(member, (str, int)):
            raise TuneInputError("member must be a species name or zero-based slot index")
        if isinstance(member, int) and not 0 <= member < len(members):
            raise TuneInputError("member slot is out of range")
        if isinstance(member, str) and not 1 <= len(member.strip()) <= 100:
            raise TuneInputError("member name must be 1 to 100 characters")

    opponents = body.get("opponents")
    top_k = body.get("topK")
    if opponents is not None:
        if not isinstance(opponents, list) or not 1 <= len(opponents) <= TUNE_FRONTIER_OPPONENTS_MAX:
            raise TuneInputError(f"opponents must contain 1 to {TUNE_FRONTIER_OPPONENTS_MAX} members")
        if not all(isinstance(opp, dict) for opp in opponents):
            raise TuneInputError("every opponent must be an object")
    else:
        if top_k is None:
            top_k = 15
        if type(top_k) is not int or not 1 <= top_k <= TUNE_FRONTIER_TOP_K_MAX:
            raise TuneInputError(f"topK must be an integer between 1 and {TUNE_FRONTIER_TOP_K_MAX}")

    ko_tier = body.get("koTier", "ohko")
    if ko_tier not in _FRONTIER_KO_TIERS:
        raise TuneInputError("koTier must be 'ohko' or '2hko'")

    survive_hits = body.get("surviveHits", 1)
    if type(survive_hits) is not int or survive_hits not in (1, 2):
        raise TuneInputError("surviveHits must be 1 or 2")

    probability = body.get("probability", "guaranteed")
    if probability not in _FRONTIER_PROBS:
        raise TuneInputError("unsupported probability target")

    conditions = body.get("conditions")
    _validate_frontier_conditions(conditions, fmt, path="conditions")

    speed_anchor = body.get("speedAnchor")
    if speed_anchor is not None:
        if isinstance(speed_anchor, bool):
            raise TuneInputError("speedAnchor must be a Speed number, opponent name, or {spe_sp}")
        if isinstance(speed_anchor, int) and not 1 <= speed_anchor <= 999:
            raise TuneInputError("speedAnchor speed must be between 1 and 999")
        if isinstance(speed_anchor, str) and not 1 <= len(speed_anchor.strip()) <= 100:
            raise TuneInputError("speedAnchor name must be 1 to 100 characters")
        if isinstance(speed_anchor, dict):
            sp = speed_anchor.get("spe_sp")
            if set(speed_anchor) != {"spe_sp"} or type(sp) is not int or not 0 <= sp <= 32:
                raise TuneInputError("speedAnchor object must be {spe_sp: 0..32}")
        elif not isinstance(speed_anchor, (int, str)):
            raise TuneInputError("speedAnchor must be a Speed number, opponent name, or {spe_sp}")

    raw_multi = body.get("includeMultiScenarios", False)
    if type(raw_multi) is not bool:
        raise TuneInputError("includeMultiScenarios must be a boolean")
    raw_natures = body.get("includeNatureBranches", False)
    if type(raw_natures) is not bool:
        raise TuneInputError("includeNatureBranches must be a boolean")
    include_multi = raw_multi
    include_natures = raw_natures

    scenarios = body.get("scenarios")
    if scenarios is not None:
        if not isinstance(scenarios, list) or len(scenarios) > TUNE_FRONTIER_SCENARIOS_MAX:
            raise TuneInputError(f"scenarios accepts at most {TUNE_FRONTIER_SCENARIOS_MAX} entries")
        for idx, sc in enumerate(scenarios):
            if not isinstance(sc, dict):
                raise TuneInputError(f"scenarios[{idx}] must be an object")
            if "member_mega_active" in sc and sc["member_mega_active"] is not None and type(sc["member_mega_active"]) is not bool:
                raise TuneInputError(f"scenarios[{idx}].member_mega_active must be a boolean")
            _validate_frontier_conditions(sc.get("conditions"), fmt, path=f"scenarios[{idx}].conditions")

    clean_team = {k: v for k, v in team.items() if k != "provenance"}
    spec: dict[str, Any] = {
        "team": clean_team,
        "format": fmt,
        "ko_tier": ko_tier,
        "survive_hits": survive_hits,
        "probability": probability,
        "include_multi_scenarios": include_multi,
        "include_nature_branches": include_natures,
    }
    if member is not None:
        spec["member"] = member
    if opponents is not None:
        spec["opponents"] = opponents
    else:
        spec["top_k"] = top_k
    if conditions:
        spec["conditions"] = conditions
    if speed_anchor is not None:
        spec["speed_anchor"] = speed_anchor
    if scenarios:
        spec["scenarios"] = scenarios

    # Workload units scale monotonically with pool depth, extra scenarios, and nature branches
    # (protective pricing pending target-host capacity measurement per frontend/design.md §9.1).
    pool_units = 2 if (opponents is None and top_k > 15) else 1
    scenario_units = len(scenarios or []) + (1 if include_multi else 0)
    nature_units = 2 * pool_units if include_natures else 0
    cost = pool_units + 1 + scenario_units + nature_units
    return spec, cost


def run_team_tune_frontier(pool: Any, body: Any,
                           workload_fn: Callable[[int], None] | None = None) -> dict[str, Any]:
    spec, cost = _validated_frontier_body(body)
    if workload_fn is not None:
        workload_fn(cost)
    with tempfile.TemporaryDirectory(prefix="pcweb-tune-frontier-") as tmp:
        tmp_dir = Path(tmp)
        spec_path = tmp_dir / "frontier_spec.json"
        session_path = tmp_dir / "session.json"
        spec_path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        session_path.write_text(json.dumps([{
            "op": "tune", "file": str(spec_path), "frontier": True,
        }], ensure_ascii=False), encoding="utf-8")
        output = pool.request_json(
            "team", ["session", str(session_path)], None, TUNE_TIMEOUT)
    return _extract_session_result(output, "tune frontier session failed")
