"""Shared request boundary for actual-set matchup batteries.

Both bridges accept the same small public shape (structured team-json or free-form team text),
canonicalize names through the resident dex worker, and invoke the team skill with a controlled
temporary file.  Keeping this here avoids the local and online UIs silently using different
parsers or matchup parameters.
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from . import mappers
from .online import builder
from .online.teamtext import extract_species, normalize_team_text, resolve_species
from .paths import SKILLS_ROOT

MATCHUP_TOP_K_MIN = 1
MATCHUP_TOP_K_MAX = 60
MATCHUP_SOURCE_MAX = 6     # one team's worth of builds
MATCHUP_TEXT_MAX = 16_000
MATCHUP_TIMEOUT = 240.0


class MatchupInputError(ValueError):
    """Client-fixable actual-matchup input error. `code` is what a page branches on (design §2.1);
    `names` are the entries it concerns, as the reader typed them."""

    def __init__(self, message: str, *, code: str = "bad_input", names: list[str] | None = None):
        super().__init__(message)
        self.code = code
        self.names = [str(n) for n in names or []]

    def detail(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": str(self)}
        if self.names:
            error["names"] = self.names
        return {"error": error}


# Refusal codes the team skill emits for a stated opponent roster (`team.py` OpponentInputError).
_SKILL_INPUT_CODES = ("bad_input", "partial_opponent", "illegal_opponents", "no_form_set")

SP_STAT_CAP = 32
SP_TOTAL_CAP = 66


def _spread(raw: Any, species: str) -> dict[str, int]:
    spread_raw = raw if isinstance(raw, dict) else {}
    spread: dict[str, int] = {}
    for key in ("hp", "atk", "def", "spa", "spd", "spe"):
        value = spread_raw.get(key) or 0
        if isinstance(value, bool):
            raise MatchupInputError(f"{species} {key} SP must be an integer")
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            raise MatchupInputError(f"{species} {key} SP must be an integer") from None
        if isinstance(value, float) and not value.is_integer():
            raise MatchupInputError(f"{species} {key} SP must be an integer")
        if not 0 <= parsed <= SP_STAT_CAP:
            raise MatchupInputError(
                f"{species} {key} SP must be between 0 and {SP_STAT_CAP}")
        spread[key] = parsed
    total = sum(spread.values())
    if total > SP_TOTAL_CAP:
        raise MatchupInputError(f"{species} SP total {total} exceeds {SP_TOTAL_CAP}")
    return spread


def _member(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("species"), str):
        return None
    species = raw["species"].strip()
    if not species:
        return None
    moves = [str(v).strip() for v in (raw.get("moves") or [])
             if isinstance(v, str) and v.strip()][:4]
    spread = _spread(raw.get("spread"), species)
    return {
        "species": species,
        "item": raw.get("item").strip() if isinstance(raw.get("item"), str) else None,
        "ability": raw.get("ability").strip() if isinstance(raw.get("ability"), str) else None,
        "nature": raw.get("nature").strip() if isinstance(raw.get("nature"), str) else None,
        "moves": moves,
        "spread": spread,
        "tera": None,
        "completeness": str(raw.get("completeness") or "extracted_set"),
    }


def _base_species_of(species: str) -> str | None:
    """The base species a 'Mega X' / 'Mega X Y' name derives from, or None for a plain name."""
    if not species.startswith("Mega "):
        return None
    rest = species[5:]
    if rest.endswith((" X", " Y", " Z")):
        rest = rest[:-2]
    return rest or None


def _canonicalize(pool: Any, members: list[dict[str, Any]]) -> list[dict[str, Any]]:
    builder.canonicalize_members(pool, members, time.monotonic() + 60)
    resolved = set(resolve_species(pool, [m["species"] for m in members]))
    return [m for m in members if m["species"] in resolved]


def _checked_members(pool: Any, members: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Canonicalize the source team; a set whose species the dex cannot resolve is an input error
    that names it, never a silently smaller team."""
    typed = [m["species"] for m in members]
    resolved = _canonicalize(pool, members)
    kept = {id(m) for m in resolved}
    missing = [name for name, m in zip(typed, members) if id(m) not in kept]
    if missing:
        raise MatchupInputError(f"unresolved species: {', '.join(missing)}",
                                code="unresolved_names", names=missing)
    return resolved


def _parse_text(pool: Any, text: str, tmp_dir: Path | None = None) -> list[dict[str, Any]]:
    norm = normalize_team_text(text)
    inline_text = norm if "\n" in norm else f"{norm}\n"
    spec_json = json.dumps([{"op": "parse", "file": inline_text}], ensure_ascii=False, separators=(",", ":"))
    out = pool.request_json("team", ["session", "--spec", "-"], spec_json, MATCHUP_TIMEOUT)
    entry = out[0] if isinstance(out, list) and out else {}
    parsed = entry.get("result") if isinstance(entry, dict) else None
    members = [_member(m) for m in ((parsed or {}).get("pokemon") or [])] \
        if entry.get("rc") == 0 else []
    clean = [m for m in members if m is not None]
    clean = _canonicalize(pool, clean)
    # Bare lists and compact prose may not produce full parser blocks. Preserve every parsed set,
    # then fill still-missing species as honest species-only rows; the UI marks incomplete inputs.
    #
    # "Already present" must include the BASE species of anything parsed as a Mega form: a member
    # written 'Mega Raichu Y' also makes the scanner see 'Raichu', and a plain name-equality check
    # let that through as a THIRD member — an item-less, move-less ghost row that computed no damage
    # at all and read as "this Pokemon can't do anything".
    have = {m["species"] for m in clean}
    have_families = {_base_species_of(name) or name for name in have}
    for name in extract_species(pool, text):
        if len(clean) >= MATCHUP_SOURCE_MAX:
            break
        family = _base_species_of(name) or name
        if name not in have and family not in have_families:
            clean.append({"species": name, "item": None, "ability": None, "nature": None,
                          "moves": [], "spread": {k: 0 for k in
                                                   ("hp", "atk", "def", "spa", "spd", "spe")},
                          "tera": None, "completeness": "observed_species_only"})
            have.add(name)
            have_families.add(family)
    return clean


def _battle_scope():
    scripts = str(SKILLS_ROOT / "pokemon-champions-team/scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import battle_scope
    return battle_scope


def _field_pool_mod():
    scripts = str(SKILLS_ROOT / "pokemon-champions-team/scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import field_pool
    return field_pool


def _validate_conditions(raw: Any) -> dict[str, Any]:
    if raw is None or raw == {}:
        return {}
    if not isinstance(raw, dict):
        raise MatchupInputError("conditions must be an object")
    try:
        return _battle_scope().conditions(raw)
    except ValueError as exc:
        raise MatchupInputError(str(exc)) from None


def _is_bare_opponent(raw: dict[str, Any]) -> bool:
    for key in ("item", "ability", "nature"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            return False
    moves = raw.get("moves")
    if isinstance(moves, list) and any(isinstance(v, str) and v.strip() for v in moves):
        return False
    spread = raw.get("spread")
    if isinstance(spread, dict) and spread:
        for v in spread.values():
            if v is None or v == 0 or v == "":
                continue
            if isinstance(v, bool):
                return False
            try:
                if float(v) != 0:
                    return False
            except (TypeError, ValueError):
                # Malformed SP value is NOT a bare opponent — hand off to _member/_spread to reject with 400.
                return False
    elif spread is not None and not isinstance(spread, dict):
        return False
    return True


def _opponent_member(raw: Any, slot_num: int) -> dict[str, Any]:
    """Validate one explicit opponent: complete set OR bare species (semi-complete/invalid rejected)."""
    if not isinstance(raw, dict) or not isinstance(raw.get("species"), str):
        raise MatchupInputError(f"opponent slot #{slot_num}: missing species")
    species = raw["species"].strip()
    if not species:
        raise MatchupInputError(f"opponent slot #{slot_num}: species is empty")
    if _is_bare_opponent(raw):
        return {"species": species}
    parsed = _member(raw)
    if parsed is None:
        raise MatchupInputError(f"opponent slot #{slot_num}: invalid member payload")
    missing = [k for k in ("ability", "nature") if not parsed.get(k)]
    if not parsed.get("moves"):
        missing.append("moves")
    if not any(parsed["spread"].values()):
        missing.append("spread")
    if missing:
        raise MatchupInputError(
            f"partial opponent set at slot #{slot_num} ({species}): provide {', '.join(missing)} or species only",
            code="partial_opponent", names=[species])
    return parsed


_SET_LINE_MARKER = re.compile(r"[@:：]|^[-•*]|\bnature\b|\b(?:evs?|ivs?|sps?)\b", re.IGNORECASE)


_NAME_SEPARATOR = re.compile(r"[,，、;；]")


def _bare_species_lines(text: str) -> list[str] | None:
    """Text that carries no set syntax and names two or more Pokémon is a roster of names: one per
    line, or several on a line separated by commas. The Showdown parser would read the lines as a
    single block and keep only the first name."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if any(_SET_LINE_MARKER.search(line) for line in lines):
        return None
    names = [name.strip() for line in lines for name in _NAME_SEPARATOR.split(line) if name.strip()]
    return names if len(names) >= 2 else None


def _parse_opponents_text_strict(pool: Any, text: str, tmp_dir: Path | None = None) -> list[dict[str, Any]]:
    """Parse explicit opponent text strictly: never silently drop unresolvable opponent blocks/lines."""
    norm = normalize_team_text(text)
    bare = _bare_species_lines(norm)
    if bare is not None:
        if len(bare) > MATCHUP_SOURCE_MAX:
            raise MatchupInputError(f"at most {MATCHUP_SOURCE_MAX} opponent sets are allowed", code="too_many_opponents")
        names = [(line, (resolve_species(pool, [line]) or [None])[0]) for line in bare]
        unresolved = [(i, line) for i, (line, name) in enumerate(names, 1) if not name]
        if unresolved:
            raise MatchupInputError(
                f"unresolved opponent species: {', '.join(f'entry {i} ({line})' for i, line in unresolved)}",
                code="unresolved_names", names=[line for _, line in unresolved])
        return [{"species": name} for _, name in names]
    inline_text = norm if "\n" in norm else f"{norm}\n"
    spec_json = json.dumps([{"op": "parse", "file": inline_text}], ensure_ascii=False, separators=(",", ":"))
    out = pool.request_json("team", ["session", "--spec", "-"], spec_json, MATCHUP_TIMEOUT)
    entry = out[0] if isinstance(out, list) and out else {}
    parsed = entry.get("result") if isinstance(entry, dict) else None
    raw_pokemon = (parsed or {}).get("pokemon") or [] if entry.get("rc") == 0 else []

    # Check if parse returned blocks; validate every slot strictly without silent dropping.
    if raw_pokemon:
        if len(raw_pokemon) > MATCHUP_SOURCE_MAX:
            raise MatchupInputError(f"at most {MATCHUP_SOURCE_MAX} opponent sets are allowed", code="too_many_opponents")
        members: list[dict[str, Any]] = []
        orig_names: list[str] = []
        for idx, row in enumerate(raw_pokemon, 1):
            if not isinstance(row, dict) or not isinstance(row.get("species"), str) or not row["species"].strip():
                raise MatchupInputError(f"opponent slot #{idx}: unreadable entry")
            orig_names.append(row["species"].strip())
            if row.get("completeness") == "observed_species_only" or _is_bare_opponent(row):
                members.append({"species": row["species"].strip()})
            else:
                members.append(_opponent_member(row, idx))
        bare_idx = {i for i, m in enumerate(members) if set(m) == {"species"}}
        canon_in = [
            {**m, "moves": m.get("moves") or [], "spread": m.get("spread") or {}}
            for m in members
        ]
        builder.canonicalize_members(pool, canon_in, time.monotonic() + 60)
        resolved = set(resolve_species(pool, [m["species"] for m in canon_in]))
        missing = [i for i, m in enumerate(canon_in) if m["species"] not in resolved]
        if missing:
            raise MatchupInputError(
                f"unresolved opponent species: {', '.join(f'slot #{i + 1} ({orig_names[i]})' for i in missing)}",
                code="unresolved_names", names=[orig_names[i] for i in missing])
        return [{"species": m["species"]} if i in bare_idx else m for i, m in enumerate(canon_in)]

    # Fallback for plain comma/newline species lists when `parse` returns no structured blocks.
    extracted = extract_species(pool, norm)
    if not extracted:
        raise MatchupInputError("no opponent Pokemon could be resolved")
    if len(extracted) > MATCHUP_SOURCE_MAX:
        raise MatchupInputError(f"at most {MATCHUP_SOURCE_MAX} opponent sets are allowed", code="too_many_opponents")
    return [{"species": name} for name in extracted]


def _parse_opponents(pool: Any, fmt: str, body: dict[str, Any], tmp_dir: Path | None = None) -> dict[str, Any] | None:
    opp_raw = body.get("opponents")
    opp_text = body.get("opponentsText")
    if opp_raw is not None and opp_text is not None:
        raise MatchupInputError("provide opponents or opponentsText, not both")
    if opp_raw is None and not (isinstance(opp_text, str) and opp_text.strip()):
        return None
    if isinstance(opp_text, str):
        if len(opp_text) > MATCHUP_TEXT_MAX:
            raise MatchupInputError(f"opponentsText exceeds {MATCHUP_TEXT_MAX} characters")
        from .team_code import resolve_text
        opp_text = resolve_text(opp_text, fmt)
        members = _parse_opponents_text_strict(pool, opp_text, tmp_dir)
    else:
        raw_list = opp_raw.get("pokemon") if isinstance(opp_raw, dict) else opp_raw
        if not isinstance(raw_list, list):
            raise MatchupInputError("opponents must be a team-json object or member array")
        if not raw_list:
            raise MatchupInputError("opponents list must not be empty")
        if len(raw_list) > MATCHUP_SOURCE_MAX:
            raise MatchupInputError(f"at most {MATCHUP_SOURCE_MAX} opponent sets are allowed", code="too_many_opponents")
        members = [_opponent_member(entry, idx) for idx, entry in enumerate(raw_list, 1)]
        orig_names = [m["species"] for m in members]
        # Canonicalize species & full-set fields while keeping bare entries bare; reject unresolved slots.
        bare_idx = {i for i, m in enumerate(members) if set(m) == {"species"}}
        canon_in = [
            {**m, "moves": m.get("moves") or [], "spread": m.get("spread") or {}}
            for m in members
        ]
        builder.canonicalize_members(pool, canon_in, time.monotonic() + 60)
        resolved = set(resolve_species(pool, [m["species"] for m in canon_in]))
        missing = [i for i, m in enumerate(canon_in) if m["species"] not in resolved]
        if missing:
            raise MatchupInputError(
                f"unresolved opponent species: {', '.join(f'slot #{i + 1} ({orig_names[i]})' for i in missing)}",
                code="unresolved_names", names=[orig_names[i] for i in missing])
        members = [{"species": m["species"]} if i in bare_idx else m for i, m in enumerate(canon_in)]
    if not members:
        raise MatchupInputError("no opponent Pokemon could be resolved")
    return {"schema_version": 1, "format": fmt, "season": None, "rule": None,
            "pokemon": members, "provenance": None}


def _parse_field_pool(pool: Any, fmt: str, body: dict[str, Any]) -> tuple[dict[str, Any] | None, int]:
    """Validate and canonicalize an optional weighted FieldBucket (`fieldPool` or `fieldPoolText`)."""
    fp_raw = body.get("fieldPool")
    fp_text = body.get("fieldPoolText")
    if fp_raw is not None and fp_text is not None:
        raise MatchupInputError("provide fieldPool or fieldPoolText, not both")
    if fp_raw is None and not (isinstance(fp_text, str) and fp_text.strip()):
        return None, 0
    if body.get("opponents") is not None or (isinstance(body.get("opponentsText"), str) and body["opponentsText"].strip()):
        raise MatchupInputError("cannot specify both opponents and fieldPool")
    if isinstance(fp_text, str) and len(fp_text) > MATCHUP_TEXT_MAX * 2:
        raise MatchupInputError(f"fieldPoolText exceeds {MATCHUP_TEXT_MAX * 2} characters")
    fp_mod = _field_pool_mod()
    try:
        bucket = fp_mod.normalize_bucket(fp_text if fp_text is not None else fp_raw, fmt)
    except ValueError as exc:
        raise MatchupInputError(str(exc)) from None

    # Canonicalize every member across all teams via the resident dex worker and reject unknown species.
    all_members: list[dict[str, Any]] = []
    orig_names: list[str] = []
    bare_flags: list[bool] = []
    spread_sources: list[str | None] = []
    team_lengths: list[int] = []
    for tm in bucket["teams"]:
        mons = tm["pokemon"]
        team_lengths.append(len(mons))
        for m in mons:
            orig_names.append(str(m.get("species") or ""))
            is_bare = m.get("spread_source") == "species_only"
            bare_flags.append(is_bare)
            spread_sources.append(m.get("spread_source"))
            all_members.append({
                "species": str(m.get("species") or ""),
                "item": m.get("item"),
                "ability": m.get("ability"),
                "nature": m.get("nature"),
                "moves": list(m.get("moves") or []),
                "spread": dict(m.get("spread") or {}),
            })
    builder.canonicalize_members(pool, all_members, time.monotonic() + 60)
    uniq_species = list(dict.fromkeys(m["species"] for m in all_members if m.get("species")))
    resolved = set(resolve_species(pool, uniq_species))
    unresolved = [orig_names[i] for i, m in enumerate(all_members) if m["species"] not in resolved]
    if unresolved:
        names = list(dict.fromkeys(unresolved))
        raise MatchupInputError(f"unresolved fieldPool species: {', '.join(names)}",
                                code="unresolved_names", names=names)

    cursor = 0
    canon_teams: list[dict[str, Any]] = []
    for tm, count in zip(bucket["teams"], team_lengths):
        cmons: list[dict[str, Any]] = []
        for idx in range(cursor, cursor + count):
            m = all_members[idx]
            if bare_flags[idx]:
                cmons.append({"species": m["species"], "spread_source": "species_only"})
            else:
                cmons.append({
                    **m,
                    "spread_source": spread_sources[idx] or "stated",
                })
        cursor += count
        canon_teams.append({**tm, "pokemon": cmons})
    canon_bucket = {**bucket, "teams": canon_teams}
    rows, _ = fp_mod.expand_bucket_to_opponent_rows(canon_bucket)
    unique_opps = len(rows)
    if unique_opps > MATCHUP_TOP_K_MAX:
        raise MatchupInputError(
            f"fieldPool expands to {unique_opps} unique opponents (limit {MATCHUP_TOP_K_MAX})"
        )
    return canon_bucket, max(1, unique_opps)


def run_actual_matchup(pool: Any, body: dict[str, Any],
                       workload_fn: Callable[[int, int], None] | None = None) -> dict[str, Any]:
    fmt = body.get("format")
    if fmt not in ("single", "double"):
        raise MatchupInputError("format must be single or double")
    try:
        top_k = int(body.get("topK", 30))
    except (TypeError, ValueError):
        raise MatchupInputError("topK must be an integer") from None
    if not MATCHUP_TOP_K_MIN <= top_k <= MATCHUP_TOP_K_MAX:
        raise MatchupInputError("topK must be between 1 and 60")

    conditions = _validate_conditions(body.get("conditions"))
    include_selection = bool(body.get("includeSelection", False))
    selection_filters = body.get("selectionFilters")
    if selection_filters is not None and not isinstance(selection_filters, dict):
        raise MatchupInputError("selectionFilters must be an object")

    text = body.get("text")
    raw_team = body.get("team")
    if text is not None and raw_team is not None:
        raise MatchupInputError("provide text or team, not both")
    if isinstance(text, str) and len(text) > MATCHUP_TEXT_MAX:
        raise MatchupInputError(f"text exceeds {MATCHUP_TEXT_MAX} characters")
    if isinstance(text, str):
        from .team_code import resolve_text
        text = resolve_text(text, fmt)

    if isinstance(text, str) and text.strip():
        members = _parse_text(pool, text)
    elif isinstance(raw_team, dict):
        raw_members = raw_team.get("pokemon")
        if not isinstance(raw_members, list):
            raise MatchupInputError("team.pokemon must be an array")
        members = [m for m in (_member(raw) for raw in raw_members) if m is not None]
        members = _checked_members(pool, members)
    else:
        raise MatchupInputError("team or text is required")

    if not members:
        raise MatchupInputError("no Pokemon could be resolved", code="unresolved_names")
    if len(members) > MATCHUP_SOURCE_MAX:
        raise MatchupInputError(f"at most {MATCHUP_SOURCE_MAX} source sets are allowed")
    opp_team = _parse_opponents(pool, fmt, body)
    fp_bucket, fp_target_count = _parse_field_pool(pool, fmt, body)
    # Online deployments inject a cheap quota callback here, after parsing/canonicalization but
    # before the expensive team-skill session. Local callers leave it unset and retain the full
    # operator range. The callback meters work; it never narrows the legal 6 x top-60 shape.
    if workload_fn is not None:
        target_count = fp_target_count if fp_bucket is not None else (len(opp_team["pokemon"]) if opp_team else top_k)
        workload_fn(len(members), target_count)
    team = {"schema_version": 1, "format": fmt, "season": None, "rule": None,
            "pokemon": members, "provenance": None}
    op_spec: dict[str, Any] = {"op": "matchup", "file": team,
                               "top_k": top_k, "view": "summary"}
    if fp_bucket is not None:
        op_spec["field_pool"] = fp_bucket
    elif opp_team is not None:
        op_spec["opponents"] = opp_team
    if conditions:
        op_spec["conditions"] = conditions
    if include_selection:
        op_spec["with_selection"] = True
        if selection_filters:
            op_spec["selection_filters"] = selection_filters
    spec_json = json.dumps([op_spec], ensure_ascii=False, separators=(",", ":"))
    out = pool.request_json("team", ["session", "--spec", "-"], spec_json, MATCHUP_TIMEOUT)
    entry = out[0] if isinstance(out, list) and out else None
    raw_res = entry.get("result") if isinstance(entry, dict) else None
    if isinstance(entry, dict) and entry.get("rc") != 0 and isinstance(raw_res, dict):
        err = raw_res.get("error")
        if isinstance(err, dict) and err.get("code") in _SKILL_INPUT_CODES:
            # The skill refuses a stated roster with its own code and the entry concerned.
            species = str(err.get("species") or "").strip()
            raise MatchupInputError(str(err.get("message") or "invalid matchup input"),
                                    code=err["code"], names=[species] if species else None)
    result = raw_res if isinstance(entry, dict) and entry.get("rc") == 0 and isinstance(raw_res, dict) else None
    if not isinstance(result, dict):
        message = entry.get("stderr") if isinstance(entry, dict) else "matchup session failed"
        raise RuntimeError(str(message or "matchup session failed"))
    selection_doc = result.pop("selection", None)
    field_plan_doc = result.pop("field_plan", None)
    field_pool_doc = result.pop("field_pool", None)
    slot_duty = mappers.map_slot_duty((result.get("check_coverage") or {}).get("slot_duty"))
    # The normalized source is returned separately so a text import can immediately become an
    # editable manual draft without asking the client to reverse-engineer calculation rows.
    return {
        "team": team,
        "result": result,
        **({"slotDuty": slot_duty} if slot_duty else {}),
        **({"selection": selection_doc} if isinstance(selection_doc, dict) else {}),
        **({"fieldPlan": field_plan_doc} if isinstance(field_plan_doc, dict) else {}),
        **({"fieldPool": field_pool_doc} if isinstance(field_pool_doc, dict) else {}),
        **({"opponents": opp_team} if opp_team else {}),
    }
