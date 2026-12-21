"""Shared deterministic diagnosis: preserve parsed builds before mapping report facts."""
from __future__ import annotations

import json
import time

from . import mappers
from .online.builder import canonicalize_members
from .online.teamtext import extract_species, normalize_team_text, resolve_species
from .team_evidence import DiagnosisInputError, bind_report, data_snapshot, input_requirements

DIAGNOSE_TEXT_MAX = 8_000
DIAGNOSE_TIMEOUT = 150.0
DIAGNOSE_TOP_K = 30


def validate_team(pool, team: dict) -> dict:
    """The legality facts a diagnosis report pairs with an already-diagnosed team."""
    spec_json = json.dumps([{"op": "validate", "file": team}], ensure_ascii=False, separators=(",", ":"))
    rows = pool.request_json("team", ["session", "--spec", "-"], spec_json, DIAGNOSE_TIMEOUT)
    row = rows[0] if isinstance(rows, list) and rows else None
    if not isinstance(row, dict) or not isinstance(row.get("result"), dict):
        raise RuntimeError("validate failed")
    return row["result"]


def run_team_diagnose(pool, text: str, fmt: str, intent: dict | None = None) -> dict:
    """Parse structured/share text, then fill genuine gaps with observed species only."""
    from .team_code import resolve_text
    snapshot = data_snapshot(pool)
    intent = intent or {"goal": "", "lockedSlots": []}
    text = resolve_text(text, fmt)
    norm = normalize_team_text(text)
    inline_text = norm if "\n" in norm else f"{norm}\n"
    parse_spec = json.dumps(
        [{"op": "parse", "file": inline_text}],
        ensure_ascii=False, separators=(",", ":"),
    )
    out = pool.request_json("team", ["session", "--spec", "-"], parse_spec, DIAGNOSE_TIMEOUT)
    entry = out[0] if isinstance(out, list) and out and isinstance(out[0], dict) else {}
    parsed = entry.get("result")
    members = [m for m in ((parsed or {}).get("pokemon") or [])
               if isinstance(m, dict) and m.get("species")] \
        if entry.get("rc") == 0 and isinstance(parsed, dict) else []
    if members:
        canonicalize_members(pool, members, time.monotonic() + 60)
        resolved = set(resolve_species(pool, [m["species"] for m in members]))
        if intent["lockedSlots"] and any(m["species"] not in resolved for m in members):
            raise DiagnosisInputError("locked coordinates cannot survive unresolved members")
        members = [m for m in members if m["species"] in resolved]
    if len(members) < 6:
        have = {m.get("species") for m in members}
        for name in extract_species(pool, text):
            if len(members) >= 6:
                break
            if name not in have:
                members.append({"species": name, "item": None, "ability": None,
                                "moves": [], "nature": None, "spread": None, "tera": None,
                                "completeness": "observed_species_only"})
                have.add(name)
    if not members:
        raise ValueError("unparseable")
    team = {"schema_version": 1, "format": fmt, "season": None, "rule": None,
            "pokemon": members[:6], "provenance": None}
    if any(slot >= len(team["pokemon"]) for slot in intent["lockedSlots"]):
        raise DiagnosisInputError("locked slot is absent")
    requirements = input_requirements(team)
    ready = all(not m["missingFields"] for m in requirements)
    diag_op: dict = {"op": "diagnose", "file": team, "aspect": "all", "with_check": ready}
    if ready:
        diag_op["top_k"] = DIAGNOSE_TOP_K
    diag_spec = json.dumps(
        [{"op": "validate", "file": team}, diag_op],
        ensure_ascii=False, separators=(",", ":"),
    )
    reports = pool.request_json("team", ["session", "--spec", "-"], diag_spec, DIAGNOSE_TIMEOUT)
    if not isinstance(reports, list) or len(reports) != 2 or any(
            not isinstance(row, dict) or not isinstance(row.get("result"), dict)
            or "error" in row["result"] for row in reports) or reports[1].get("rc") != 0:
        raise RuntimeError("diagnose session failed")
    if data_snapshot(pool) != snapshot:
        raise RuntimeError("diagnosis data changed during calculation")
    report = mappers.map_diagnose_report(team, reports[0]["result"], reports[1]["result"])
    variants = ((reports[1]["result"].get("check_coverage") or {})
                .get("check_coverage") or {}).get("by_opponent") or []
    return bind_report(report, snapshot, intent, requirements, variants)
