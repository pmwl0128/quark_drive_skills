#!/usr/bin/env python
"""Champions registration rule constants, centralized (delegates to sibling ``quark_core``).

These are the registration-period constants the validator (and tune's budget check) enforce.
Centralizing them in ``quark_core.rules`` keeps skills and Bridge in exact agreement while
preserving backward-compatible module exports and test injection hooks (``_META_CURRENT``).
"""
from __future__ import annotations

import hashlib as _hashlib
from importlib.util import module_from_spec as _module_from_spec, spec_from_file_location as _spec_from_file_location
from pathlib import Path
import sys as _sys
from typing import Any


def _sibling_load_core():
    """Bind strictly to THIS installation tree's sibling `stat_keys.py` so preloaded modules
    from another checkout/tree can never be borrowed across trees (#10)."""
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
        spec = _spec_from_file_location(mod_name, sk_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load sibling stat_keys at {sk_path}")
        mod = _module_from_spec(spec)
        _sys.modules[mod_name] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            _sys.modules.pop(mod_name, None)
            raise
    return mod.load_core


load_core = _sibling_load_core()

_core_rules = load_core("rules")
_core_env = load_core("adapters.env")

RuleSet = _core_rules.RuleSet
_M_B = _core_rules._M_B
_M_C = _core_rules._M_C
_M_D = _core_rules._M_D
_RULES: dict[str, RuleSet] = _core_rules.REVIEWED_RULES
ADDITIVE_PREDECESSORS = _core_rules.ADDITIVE_PREDECESSORS
SEASON_RULE: dict[str, str] = _core_rules.SEASON_RULE
SPREAD_STAT_KEYS = _core_rules.SPREAD_STAT_KEYS
UnsupportedRulesetError = _core_rules.UnsupportedRulesetError
is_reviewed = _core_rules.is_reviewed
rule_for_season = _core_rules.rule_for_season
previous_rule = _core_rules.previous_rule

_META_CURRENT = (
    Path(__file__).resolve().parents[2]
    / "pokemon-champions-meta" / "data" / "current.json"
)


_CURRENT_RULE_CACHE: dict[str, tuple[int, int, str]] = {}


def current_rule() -> str:
    try:
        target = Path(_META_CURRENT)
        st = target.stat()
        key = str(target)
        cached = _CURRENT_RULE_CACHE.get(key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
        rule = _core_env.current_rule_from_manifest(_META_CURRENT)
        _CURRENT_RULE_CACHE[key] = (st.st_mtime_ns, st.st_size, rule)
        return rule
    except OSError:
        return _core_env.current_rule_from_manifest(_META_CURRENT)


def get_ruleset(season: str | None = None, rule: str | None = None) -> RuleSet:
    """Return a reviewed ruleset; reject unknown or contradictory explicit context."""
    explicit_rule = (rule or "").strip().upper() or None
    explicit_season = (season or "").strip() or None
    default = None if (explicit_rule or explicit_season) else current_rule()
    return _core_rules.resolve_ruleset(
        season=season,
        rule=rule,
        default_rule=default,
        season_map=SEASON_RULE,
    )


def legal_spread(spread: dict[str, Any] | None, rs: RuleSet | None = None) -> bool:
    """True when an SP spread respects the ruleset caps."""
    return _core_rules.legal_spread(spread, rs or get_ruleset())
