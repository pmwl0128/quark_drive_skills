"""Which team operator runs record session artifacts in Quark Drive Console."""
from __future__ import annotations

import json
import sys

from .mappers import _TEAM_SCRIPTS

GATES: dict[str, tuple[tuple[str, str, str | None], ...]] = {
    "frame": (("frame", "output", None),),
    "slate-evaluate": (("slate", "output", None),),
    "tune": (("tune-result", "output", None),),
    "diagnose": (("team", "input", "file"), ("diagnose", "output", None)),
    "review": (("review", "output", None),),
    "try": (("trial", "output", None),),
}
_ALIASES = {"slate_evaluate": "slate-evaluate"}


def gate_name(op: dict) -> str | None:
    name = _ALIASES.get(op.get("op"), op.get("op"))
    return name if name in GATES else None


def _slate_summary(result):
    if str(_TEAM_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(_TEAM_SCRIPTS))
    import slate
    return slate.project_slate(result, "summary")


def gate_artifacts(op: dict, inputs: dict[str, bytes], row: dict) -> list[tuple[str, bytes]]:
    name = gate_name(op)
    if name is None or not isinstance(row, dict) or row.get("error") is not None:
        return []
    result = row.get("result")
    if not isinstance(result, (dict, list)):
        return []
    if name == "diagnose" and isinstance(result, dict) and result.get("kind") == "review":
        name = "review"
    out: list[tuple[str, bytes]] = []
    for kind, source, field in GATES[name]:
        if source == "input":
            if field in inputs:
                out.append((kind, inputs[field]))
            continue
        value = _slate_summary(result) if name == "slate-evaluate" else result
        if name in {"review", "try"} and isinstance(result, dict) and not result.get("error"):
            if str(_TEAM_SCRIPTS) not in sys.path:
                sys.path.insert(0, str(_TEAM_SCRIPTS))
            import team_review
            value = team_review.project(result, "summary")
        elif name == "tune" and isinstance(result, dict) and result.get("kind") == "tune_frontier" and not result.get("error"):
            if str(_TEAM_SCRIPTS) not in sys.path:
                sys.path.insert(0, str(_TEAM_SCRIPTS))
            import team_views
            value = team_views.project(result, "tune")
        out.append((kind, json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")))
    return out
