"""Shared pure-Python core package alongside the four public Quark Drive skills.

This directory is a shared runtime library (NOT a fifth skill and never ships a ``SKILL.md``).
It exposes only pure functions and read-only contracts: no CLI/Bridge/dev/model_train imports,
no filesystem writes, no network access, and no credential loading.
"""
from __future__ import annotations

from typing import Any

__version__ = "0.1.0"
CORE_API_VERSION = 1

STAT_KEYS: tuple[str, ...] = ("hp", "atk", "def", "spa", "spd", "spe")
LEGACY_STATS: dict[str, str] = {"at": "atk", "df": "def", "sa": "spa", "sd": "spd", "sp": "spe"}
ENGINE_STATS: dict[str, str] = {"hp": "hp", **{canonical: legacy for legacy, canonical in LEGACY_STATS.items()}}


def canonical_spread(spread: dict[str, Any]) -> dict[str, Any]:
    """Normalize SP/stat keys to canonical ``hp/atk/def/spa/spd/spe`` and reject conflicting aliases."""
    out: dict[str, Any] = {}
    for key, value in spread.items():
        canonical = LEGACY_STATS.get(key, key)
        if canonical in out and (type(out[canonical]) is not type(value) or out[canonical] != value):
            raise ValueError(f"conflicting SP aliases for {canonical}: use hp/atk/def/spa/spd/spe")
        out[canonical] = value
    return out


__all__ = (
    "__version__",
    "CORE_API_VERSION",
    "STAT_KEYS",
    "LEGACY_STATS",
    "ENGINE_STATS",
    "canonical_spread",
)
