"""Read-only environment authority adapter for ``current.json`` and dex build timestamps.

Single source of truth for reading ``pokemon-champions-meta/data/current.json``.
Strictly read-only; never mutates data files or guesses missing regulation constants.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..rules import SEASON_RULE, UnsupportedRulesetError
from .calc_host import default_skills_root


def meta_current_path(skills_root: Path | None = None) -> Path:
    root = (skills_root or default_skills_root()).resolve()
    return root / "pokemon-champions-meta" / "data" / "current.json"


def dex_json_path(skills_root: Path | None = None) -> Path:
    root = (skills_root or default_skills_root()).resolve()
    return root / "pokemon-champions-dex" / "data" / "champions_dex.json"


def read_current_manifest(path: Path | None = None, *, skills_root: Path | None = None) -> dict[str, Any]:
    target = (path or meta_current_path(skills_root)).resolve()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"cannot read current environment manifest {target}: {exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"invalid current environment manifest {target}: expected JSON object")
    return data


def read_current_authority(
    path: Path | None = None,
    *,
    skills_root: Path | None = None,
) -> tuple[str, str]:
    """Return ``(current_season, current_rule)`` validated against ``SEASON_RULE``; fail-closed."""
    target = (path or meta_current_path(skills_root)).resolve()
    try:
        cur = read_current_manifest(target)
        current = cur.get("current") or {}
        season = current.get("season")
        rule = current.get("rule")
        if not season or not rule:
            raise RuntimeError("current season/rule is incomplete")
        recorded = (cur.get("seasons") or {}).get(season, {}).get("rule")
        pinned = SEASON_RULE.get(season)
        if pinned is None:
            raise RuntimeError(f"current season {season!r} is absent from the reviewed season map")
        if recorded and recorded != rule:
            raise RuntimeError(f"current rule {rule!r} conflicts with season record {recorded!r}")
        if pinned != rule:
            raise RuntimeError(f"current rule {rule!r} conflicts with pinned season map {pinned!r}")
        return str(season), str(rule)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"cannot resolve current environment from {target}: {exc}") from exc


def current_rule_from_manifest(
    path: Path | None = None,
    *,
    skills_root: Path | None = None,
) -> str:
    target = (path or meta_current_path(skills_root)).resolve()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        rule = (data.get("current") or {}).get("rule")
    except Exception as exc:  # noqa: BLE001
        raise UnsupportedRulesetError(
            f"cannot read current regulation authority {target}: {exc}"
        ) from exc
    if not isinstance(rule, str) or not rule:
        raise UnsupportedRulesetError(f"current regulation is missing in {target}")
    return rule.upper()


def rule_for_season_manifest(
    season: str | None,
    *,
    path: Path | None = None,
    skills_root: Path | None = None,
) -> str | None:
    """Resolve regulation for ``season`` preferring ``current.json``, falling back to ``SEASON_RULE``."""
    if not season:
        return None
    target = (path or meta_current_path(skills_root)).resolve()
    try:
        cur = json.loads(target.read_text(encoding="utf-8"))
        row = (cur.get("seasons") or {}).get(season) or {}
        if row.get("rule"):
            return str(row["rule"])
    except Exception:  # noqa: BLE001
        pass
    return SEASON_RULE.get(season)


def base_as_of(
    *,
    dex_path: Path | None = None,
    meta_path: Path | None = None,
    skills_root: Path | None = None,
) -> dict[str, str | None]:
    """Best-effort read-only base build timestamps (missing files -> None)."""
    out: dict[str, str | None] = {"dex_built_at": None, "meta_updated_at": None}
    try:
        d_path = (dex_path or dex_json_path(skills_root)).resolve()
        out["dex_built_at"] = json.loads(d_path.read_text(encoding="utf-8")).get("built_at")
    except Exception:  # noqa: BLE001
        pass
    try:
        m_path = (meta_path or meta_current_path(skills_root)).resolve()
        cur = json.loads(m_path.read_text(encoding="utf-8"))
        season = (cur.get("current") or {}).get("season")
        out["meta_updated_at"] = (cur.get("seasons") or {}).get(season, {}).get("updated_at")
    except Exception:  # noqa: BLE001
        pass
    return out


__all__ = (
    "base_as_of",
    "current_rule_from_manifest",
    "dex_json_path",
    "meta_current_path",
    "read_current_authority",
    "read_current_manifest",
    "rule_for_season_manifest",
)
