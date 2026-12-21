#!/usr/bin/env python
"""Environment stamp + context consistency.

The skill serves only the CURRENT environment — it does not do version alignment.
But inputs still carry season/rule, and the bases (dex/meta) are time-sensitive, so two things must
hold for results to be explainable and not silently computed against the wrong base:

  1. every output carries the environment it was computed against (season / rule / as_of);
  2. if the build-context names a season/rule that differs from the current base, say so loudly
     (we still compute against the current base — that's all the bases provide — but never silently).

`as_of` is best-effort provenance read from the sibling bases (dex `built_at`, meta `updated_at`).
It is metadata, not battle data, and never required: if a base file isn't readable it's simply None.
The current season/rule are the team skill's declared current environment (tracks CLAUDE.md /
meta `current.json`); the rule constants themselves live in rules.py.
"""
from __future__ import annotations

import hashlib as _hashlib
import importlib.util as _importlib_util
import json
from pathlib import Path
import sys as _sys
from typing import Any

import team_i18n as i18n
from rules import SEASON_RULE


def _sibling_load_core():
    sk_path = Path(__file__).resolve().with_name("stat_keys.py").resolve()
    existing = _sys.modules.get("stat_keys")
    if existing is not None and getattr(existing, "__file__", None):
        try:
            if Path(existing.__file__).resolve() == sk_path:
                return existing.load_core
        except OSError:
            pass
    tag = _hashlib.sha256(str(sk_path).encode("utf-8")).hexdigest()[:12]
    mod_name = f"_team_stat_keys_{tag}"
    mod = _sys.modules.get(mod_name)
    if mod is None:
        spec = _importlib_util.spec_from_file_location(mod_name, sk_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load sibling stat_keys at {sk_path}")
        mod = _importlib_util.module_from_spec(spec)
        _sys.modules[mod_name] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            _sys.modules.pop(mod_name, None)
            raise
    return mod.load_core


load_core = _sibling_load_core()

_core_env = load_core("adapters.env")

SKILL_DIR = Path(__file__).resolve().parents[1]
SKILLS_ROOT = SKILL_DIR.parent
_DEX_JSON = SKILLS_ROOT / "pokemon-champions-dex" / "data" / "champions_dex.json"
_META_CURRENT = SKILLS_ROOT / "pokemon-champions-meta" / "data" / "current.json"

_FALLBACK_SEASON_RULE = SEASON_RULE       # single source (quark_core.rules); do not re-declare a local copy
def _meta_current() -> tuple[str, str]:
    """Current season/rule from the sibling manifest; missing authority is a hard error."""
    return _core_env.read_current_authority(_META_CURRENT)


CURRENT_SEASON, CURRENT_RULE = _meta_current()


def rule_for_season(season: str | None) -> str | None:
    """Known regulation for a season, preferring meta/current.json and falling back to pinned constants."""
    return _core_env.rule_for_season_manifest(season, path=_META_CURRENT)


def base_as_of(*, dex_path: Path | None = None, meta_path: Path | None = None) -> dict[str, str | None]:
    """Best-effort base build timestamps for provenance. Read-only; missing files -> None."""
    return _core_env.base_as_of(dex_path=dex_path or _DEX_JSON, meta_path=meta_path or _META_CURRENT)


def resolve(season: str | None = None, rule: str | None = None, *,
            as_of: dict | None = None,
            data_season: str | None = None, data_rule: str | None = None,
            data_seasons: list[str] | None = None) -> tuple[dict[str, Any], list[str]]:
    """Return (environment stamp, warnings).

    The dex/meta BASES only serve the current environment, so a build-context that requested a
    different season/rule produces a warning (not a silent substitution) and the stamp's
    `season`/`rule` reflect the current base actually used. `as_of` is injectable for tests.

    `data_season`/`data_rule`/`data_seasons` are for results whose DATA is served from a real-team
    partition or rule pool rather than the current-only bases. A `repset --season M-2` query genuinely
    reads M-2 teams; a default build query reads every eligible partition for the current rule. Record
    that data provenance explicitly instead of pretending it is the top-level current season.
    """
    warnings: list[str] = []
    if season and season != CURRENT_SEASON:
        warnings.append(i18n.Msg("env_season_mismatch", season=season, base=CURRENT_SEASON))
    if rule and rule != CURRENT_RULE:
        warnings.append(i18n.Msg("env_rule_mismatch", rule=rule, base=CURRENT_RULE))
    stamp: dict[str, Any] = {
        "season": CURRENT_SEASON,
        "rule": CURRENT_RULE,
        "as_of": as_of if as_of is not None else base_as_of(),
    }
    if data_season is not None or data_rule is not None:
        # The dex used for canonicalization is still current (top-level season/rule), but the real-team
        # DATA is the named partition — surface it explicitly so a consumer/cache never reads the
        # current base stamp as the data's provenance.
        stamp["data_season"] = data_season
        stamp["data_rule"] = data_rule
    if data_seasons is not None:
        stamp["data_seasons"] = list(data_seasons)
    return stamp, warnings
