"""Pure deterministic Champions registration legality helpers.

Zero I/O, zero CLI/Bridge imports. Shared by ``validate_team.py`` and any host needing
dex-independent hard legality checks (team size, move counts/uniqueness, SP caps, Species/Item
Clauses, and three-state ``valid`` / ``invalid`` / ``unknown`` verdicts).
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from . import STAT_KEYS
from .rules import RuleSet, SPREAD_STAT_KEYS


def norm_key(value: str | None) -> str:
    return (value or "").strip().lower()


def legality_status(error_count: int, skipped_count: int) -> str:
    """Three-state legality: concrete errors beat skipped checks; incomplete checks yield 'unknown'."""
    if error_count > 0:
        return "invalid"
    if skipped_count > 0:
        return "unknown"
    return "valid"


def legality_confidence(status: str) -> str:
    return "low" if status == "unknown" else "high"


def incomplete_member_reason(
    *,
    completeness: str | None,
    moves: Sequence[str] | None,
    ability: str | None,
) -> str | None:
    """Return missing-field reason for tagged incomplete sets, or None when hard-checkable."""
    if completeness == "observed_species_only":
        return "species only"
    if completeness not in ("extracted_set", "inferred_set"):
        return None
    missing: list[str] = []
    if not moves:
        missing.append("moves")
    if not ability:
        missing.append("ability")
    return ", ".join(missing) if missing else None


def check_member_moves(
    moves: Sequence[str] | None,
    *,
    cap: int,
) -> tuple[bool, list[str]]:
    """Return ``(too_many_moves, duplicate_moves)`` for a single member's move list."""
    if not moves:
        return False, []
    too_many = len(moves) > cap
    seen: set[str] = set()
    dups: list[str] = []
    for mv in moves:
        k = norm_key(mv)
        if k and k in seen:
            dups.append(str(mv))
        elif k:
            seen.add(k)
    return too_many, dups


def check_member_spread(
    spread: Mapping[str, Any] | None,
    rs: RuleSet,
    *,
    ordered_stats: Sequence[str] = STAT_KEYS,
) -> list[tuple[str, dict[str, Any]]]:
    """Check one member's SP dict against ``rs`` caps; returns deferred ``(code, params)`` tuples."""
    if not spread:
        return []
    stat_set = set(ordered_stats)
    bad = sorted(
        str(k) for k, v in spread.items()
        if k not in stat_set or isinstance(v, bool) or not isinstance(v, int) or v < 0
    )
    if bad:
        return [("val_sp_shape", {"bad": ", ".join(bad), "keys": "/".join(ordered_stats)})]
    findings: list[tuple[str, dict[str, Any]]] = []
    over = [s.upper() for s in ordered_stats if int(spread.get(s, 0)) > rs.sp_per_stat_cap]
    total = sum(int(spread.get(s, 0)) for s in ordered_stats)
    if over:
        findings.append(("val_sp_over", {"cap": rs.sp_per_stat_cap, "over": ", ".join(over)}))
    if total > rs.sp_total_cap:
        findings.append(("val_sp_total", {"total": total, "cap": rs.sp_total_cap}))
    return findings


def find_clause_duplicates(groups: Mapping[str, Sequence[str]]) -> list[tuple[str, list[str]]]:
    """Return ``(normalized_key, members)`` pairs where a Species/Item Clause group has >1 entry."""
    return [(k, list(members)) for k, members in groups.items() if len(members) > 1]


__all__ = (
    "check_member_moves",
    "check_member_spread",
    "find_clause_duplicates",
    "incomplete_member_reason",
    "legality_confidence",
    "legality_status",
    "norm_key",
)
