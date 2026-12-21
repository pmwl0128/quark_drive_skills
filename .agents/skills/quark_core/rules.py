"""Pure Champions registration ruleset constants and predicates.

Single source of truth shared across skills and Bridge.
Strictly I/O-free: manifest reading lives in ``quark_core.adapters.env``.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from . import STAT_KEYS


@dataclass(frozen=True)
class RuleSet:
    rule: str
    sp_per_stat_cap: int       # max SP on a single stat
    sp_total_cap: int          # max SP across all six stats
    team_min: int              # registered team size lower bound
    team_max: int              # registered team size upper bound
    species_clause: bool       # each base species at most once
    item_clause: bool          # each held item at most once
    moves_per_pokemon: int = 4 # max moves on a single member (distinct)


_M_B = RuleSet(
    rule="M-B", sp_per_stat_cap=32, sp_total_cap=66,
    team_min=3, team_max=6, species_clause=True, item_clause=True,
    moves_per_pokemon=4,
)
_M_C = RuleSet(
    rule="M-C", sp_per_stat_cap=32, sp_total_cap=66,
    team_min=3, team_max=6, species_clause=True, item_clause=True,
    moves_per_pokemon=4,
)
_M_D = RuleSet(
    rule="M-D", sp_per_stat_cap=32, sp_total_cap=66,
    team_min=3, team_max=6, species_clause=True, item_clause=True,
    moves_per_pokemon=4,
)

REVIEWED_RULES: dict[str, RuleSet] = {"M-B": _M_B, "M-C": _M_C, "M-D": _M_D}
ADDITIVE_PREDECESSORS: dict[str, tuple[str, ...]] = {
    "M-C": ("M-A", "M-B"),
    "M-D": ("M-A", "M-B", "M-C"),
}
SEASON_RULE: dict[str, str] = {
    "M-1": "M-A",
    "M-2": "M-A",
    "M-3": "M-B",
    "M-4": "M-B",
    "M-5": "M-B",
    "M-6": "M-C",
    "M-7": "M-C",
    "M-8": "M-C",
    "M-9": "M-D",
}
SPREAD_STAT_KEYS: frozenset[str] = frozenset(STAT_KEYS)


class UnsupportedRulesetError(ValueError):
    """The requested season/rule has no reviewed registration contract."""


def is_reviewed(rule: str | None) -> bool:
    """True when ``rule`` has a reviewed registration contract in ``REVIEWED_RULES``."""
    return bool(rule) and str(rule).upper() in REVIEWED_RULES


def rule_for_season(
    season: str | None,
    *,
    season_map: Mapping[str, str] = SEASON_RULE,
) -> str | None:
    """Return the registered regulation for ``season``, or None if unmapped."""
    return season_map.get(season) if season else None


def previous_rule(rule: str | None) -> str | None:
    """Return the immediately preceding regulation in ``SEASON_RULE`` order, or None."""
    if not rule:
        return None
    target = str(rule).upper()
    order = list(dict.fromkeys(SEASON_RULE.values()))
    if target in order:
        idx = order.index(target)
        return order[idx - 1] if idx > 0 else None
    preds = ADDITIVE_PREDECESSORS.get(target)
    return preds[-1] if preds else None


def resolve_ruleset(
    *,
    season: str | None = None,
    rule: str | None = None,
    default_rule: str | None = None,
    season_map: Mapping[str, str] = SEASON_RULE,
) -> RuleSet:
    """Pure ruleset lookup; rejects unknown or contradictory season/rule pairs fail-closed."""
    season_rule = rule_for_season(season, season_map=season_map)
    explicit_rule = (rule or "").upper() or None
    if season and season_rule is None:
        raise UnsupportedRulesetError(f"season {season!r} has no registered regulation")
    if season_rule and explicit_rule and season_rule != explicit_rule:
        raise UnsupportedRulesetError(
            f"season {season!r} belongs to {season_rule!r}, not {explicit_rule!r}"
        )
    resolved = explicit_rule or season_rule or ((default_rule or "").upper() or None)
    if not resolved or resolved not in REVIEWED_RULES:
        raise UnsupportedRulesetError(
            f"registration rules for {resolved!r} are not reviewed; refusing compatibility fallback"
        )
    return REVIEWED_RULES[resolved]


def legal_spread(spread: Mapping[str, Any] | None, rs: RuleSet) -> bool:
    """True iff every key is a canonical SP stat and values are real ints within per-stat & total caps."""
    total = 0
    for k, v in (spread or {}).items():
        if (
            k not in SPREAD_STAT_KEYS
            or isinstance(v, bool)
            or not isinstance(v, int)
            or not 0 <= v <= rs.sp_per_stat_cap
        ):
            return False
        total += v
    return total <= rs.sp_total_cap


__all__ = (
    "ADDITIVE_PREDECESSORS",
    "REVIEWED_RULES",
    "RuleSet",
    "SEASON_RULE",
    "SPREAD_STAT_KEYS",
    "UnsupportedRulesetError",
    "is_reviewed",
    "legal_spread",
    "previous_rule",
    "resolve_ruleset",
    "rule_for_season",
)
