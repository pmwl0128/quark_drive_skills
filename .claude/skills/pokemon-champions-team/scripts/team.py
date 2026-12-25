#!/usr/bin/env python
"""Pokemon Champions team CLI (M1).

Commands:
  parse     <file>            Parse team-json or Showdown text -> canonical team-json.
  validate  <file>            Validate a team against Champions rules (uses sibling dex skill).
  diagnose  <file>            [M2] team diagnostics: defense/offense/speed/roles (--aspect; default all).
  select    <file>            [M2/M3] 6v6 selection matrix / candidate fill.

Options:
  --format md|json            md (default) = readable report; json = programmatic.
  --context <file>            build-context JSON (intent/constraints; schema.md §7). Used by validate
                              for owned_only checks; consumed more by M2/M3.

Use --format json for programmatic output.
"""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import hashlib
import argparse
import json
import sys
from pathlib import Path
from typing import Any

for stream in (sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8")

sys.path.insert(0, str(Path(__file__).resolve().parent))
from team_io import load_team, load_context, team_from_dict, context_from_dict  # noqa: E402
import landscape  # noqa: E402
import team_views  # noqa: E402
import query_identity  # noqa: E402
import nested_names  # noqa: E402
import speed_ladder  # noqa: E402
import counters  # noqa: E402
import ko_scan  # noqa: E402
import scenario  # noqa: E402
import threshold  # noqa: E402
import team_facts  # noqa: E402
import diversity  # noqa: E402
from landscape import landscape_from_teams as run_landscape  # noqa: E402
import frame  # noqa: E402
from slate import evaluate_slate as run_slate, slate_shape_error, project_slate, target_rows  # noqa: E402
from rules import get_ruleset  # noqa: E402
import rules  # noqa: E402
import team_profile  # noqa: E402
from validate_team import validate, format_report  # noqa: E402
from dexlink import lookup_pokemon, lookup_moves, canonicalize_species, canonicalize_fields, resolve_names, DexUnavailable  # noqa: E402
from matchup import (  # noqa: E402
    effective_member, member_actor,
)
from diagnose import (  # noqa: E402
    diagnose_defense, format_defense_md, diagnose_offense, format_offense_md,
    diagnose_speed, format_speed_md, diagnose_roles, format_roles_md,
)
from tune import tune as run_tune, format_tune_md  # noqa: E402
from ncplink import damage_vs, damage_batch, NcpUnavailable, NcpInputError  # noqa: E402
from speedlink import speed_batch  # noqa: E402
from metalink import (  # noqa: E402
    nature_distribution, usage_top_k, MetaUnavailable,
)
from selection import select as run_select, format_selection_md  # noqa: E402
from matchup import (  # noqa: E402
    matchup as run_matchup, format_matchup_md, format_check_coverage_md, project_matchup,
    normalize_top_k, MATCHUP_TOP_K_MIN, MATCHUP_TOP_K_MAX, MATCHUP_TOP_K_DEFAULT,
)
from fill import fill as run_fill, format_fill_md  # noqa: E402
from replace_impact import replace_impact as run_replace, format_replace_impact_md  # noqa: E402
from dexlink import lookup_items  # noqa: E402
import sources  # noqa: E402
import repset  # noqa: E402
import libsearch  # noqa: E402
import observed  # noqa: E402
import oppcache  # noqa: E402
import metalink  # noqa: E402
import topmeta  # noqa: E402
import contracts  # noqa: E402
import environment  # noqa: E402
import worker  # noqa: E402
import team_i18n as i18n  # noqa: E402
import field_pool  # noqa: E402
from stat_keys import canonical_spreads, load_core  # noqa: E402
from team_output import emit_json, output_options, output_path, protect_inputs, OutputError  # noqa: E402

_core_flags = load_core("flags")
_core_errors = load_core("errors")

FILE_FIELDS = frozenset({
    "file", "context", "frame_output", "seen_teams", "set", "conditions", "changes", "focus", "opponents", "field_pool", "image2", "team", "notes",
})


def _gate_status(out: dict) -> dict:
    """Put the actionable verdict first."""
    kind = out.get("kind")
    if out.get("refused"):
        verdict, next_step = "refused", out["refused"].get("reason", "fix the input and rerun")
    elif kind == "frame":
        verdict = "ready" if out.get("skeletons") else "no_frames"
        next_step = ("assemble candidates from the grounded sets" if out.get("skeletons")
                     else "inspect the data scope and grounding gaps before assembling")
    elif kind == "slate-evaluate":
        verdict = "survivors" if out.get("survivors") else "no_survivors"
        next_step = ("compare survivor trade-offs and run tune if needed" if out.get("survivors")
                     else "revise candidates using elimination reasons and rerun slate-evaluate")
    else:
        verdict = "pass" if out.get("pass") is not False else "fail"
        next_step = "continue with evaluated facts"
    return {"verdict": verdict, "next_step": next_step, **out}


def _emit_gate(out: dict, fail_on_verdict: bool = False, view: str = "full") -> int:
    out = _gate_status(out)
    emit_json(out, view=view, projector=project_slate if out.get("kind") == "slate-evaluate" else None)
    if out.get("refused"):
        return 2
    failed = out["verdict"] in {"no_frames", "no_survivors", "fail"}
    return 1 if fail_on_verdict and failed else 0


def _load_team(path: str):
    """load_team + fuzzy species canonicalization. Returns (team, name_flags).

    A USER-typed species typo (garchmp -> Garchomp) is auto-corrected here, BEFORE validate/diagnose,
    so every command operates on canonical names and validate stays strict. The corrections
    (name_flags) are surfaced in output, never silent. Ambiguous/unresolved names are left as-is for
    validate to flag (with suggestions). Dex down -> no correction (honest degradation)."""
    loaded = load_team(path)
    flags = []
    try:
        flags += canonicalize_species(loaded)
        flags += canonicalize_fields(loaded)
    except DexUnavailable:
        pass
    return loaded, flags


def _dex_resolve(names: list[str]) -> dict:
    """Fuzzy pokemon resolve with the standard degrade (dex down -> {}). ONE bridge for every gate:
    the P2 front gate and the P6 back gate recompute the SAME context audit through it — a second
    copy drifting apart would make the two gates disagree about the same context (self-audit
    2026-07-03)."""
    try:
        return resolve_names(names, "pokemon", fuzzy=True)
    except DexUnavailable:
        return {}


def _canon_team_json(team: dict) -> tuple:
    """ONE canonicalization for a candidate team dict -> (canonical dict, name_resolution flags):
    feeds species extraction, validate, profile AND the battery/claim recompute — shared by the P5
    and P6 gates so a fuzzy-correction policy change can never split them.

    Item/ability/nature/move fields normalize through the same public resolver. Approximate readings
    return flags; unresolved fields stay verbatim for strict validation. Original receipt inputs
    are never mutated."""
    t = team_from_dict(team)
    flags = []
    try:
        flags += canonicalize_species(t)
        flags += canonicalize_fields(t)
    except DexUnavailable:
        pass
    return t.to_dict(), flags


def _battle_team_view(team: dict) -> dict:
    projected, _ = query_identity.battle_view([team])
    return projected[0]


def _dex_fact_fns(teams: list[dict], extra_species: set[str] | None = None) -> tuple:
    """The library-page prefetch ritual, ONE owner (landscape and observed both profile stored
    teams through it): sweep species/moves/items across the teams, resolve Mega forms via
    item.required_by, and return the three dict-backed fns team_profile/landscape consume — three
    sibling batches total, zero per-team subprocess. Raises DexUnavailable; the CALLER picks the
    policy (landscape refuses, observed degrades to signal-less rows)."""
    species: set[str] = set(extra_species or ())
    moves: set[str] = set()
    items: set[str] = set()
    for t in teams:
        for m in t.get("pokemon", []):
            if m.get("species"):
                species.add(m["species"])
            moves.update(mv for mv in (m.get("moves") or []) if mv)
            if m.get("item"):
                items.add(m["item"])
    item_info = lookup_items(sorted(items)) if items else {}
    forms = {f for it in item_info.values() for f in (it.get("required_by") or [])}
    facts = lookup_pokemon(sorted(species | forms)) if species else {}
    move_facts = lookup_moves(sorted(moves)) if moves else {}
    return (lambda names: {n: facts.get(n, {"found": False}) for n in names},
            lambda names: {n: move_facts.get(n, {}) for n in names},
            lambda names: {n: item_info.get(n, {"found": False, "required_by": []}) for n in names})


_ORIG_DEX_FACT_FNS = _dex_fact_fns
_ORIG_FRAME_FROM_TEAMS = frame.frame_from_teams
_ORIG_BATTLE_VIEW = query_identity.battle_view
_FRAME_PROFILE_GEN: tuple[str, int, int] | None = None
_FRAME_PROFILE_CACHE: dict[str, dict[str, Any]] = {}
_BATTLE_VIEW_CACHE: dict[tuple[str, int, int], tuple[list[dict[str, Any]], Any]] = {}
_COPY_INDEX_CACHE: dict[tuple[str, str | None, str | None, int, int], dict[str, Any]] = {}


def _get_frame_profile_cache() -> dict[str, dict[str, Any]] | None:
    global _FRAME_PROFILE_GEN
    import dexlink as _dl
    if (
        _dex_fact_fns is not _ORIG_DEX_FACT_FNS
        or frame.frame_from_teams is not _ORIG_FRAME_FROM_TEAMS
        or not _dl._cache_enabled()
    ):
        return None
    if _FRAME_PROFILE_GEN != _dl._CACHE_GEN:
        _FRAME_PROFILE_GEN = _dl._CACHE_GEN
        _FRAME_PROFILE_CACHE.clear()
        _BATTLE_VIEW_CACHE.clear()
    return _FRAME_PROFILE_CACHE


def _cached_battle_view(fmt: str, teams: list[dict[str, Any]],
                        extra: list[dict[str, Any]] | None = None):
    """Memoize whole-library `query_identity.battle_view(teams)` across `repset` / `slate` calls."""
    import dexlink as _dl
    if query_identity.battle_view is not _ORIG_BATTLE_VIEW or not _dl._cache_enabled():
        return query_identity.battle_view(teams, extra)
    if _FRAME_PROFILE_GEN != _dl._CACHE_GEN:
        _get_frame_profile_cache()
    bkey = (fmt, id(teams), len(teams))
    cached = _BATTLE_VIEW_CACHE.get(bkey)
    if cached is None:
        projected, base_id = query_identity.battle_view(teams)
        _BATTLE_VIEW_CACHE[bkey] = (projected, base_id)
    else:
        projected, base_id = cached
    if not extra:
        return projected, base_id
    # Validate/collect gaps for `extra` without re-projecting all 6,433 stored library teams.
    extra_id = query_identity.Forms(list(extra))
    if extra_id.gaps:
        combined_gaps = list(base_id.gaps)
        for g in extra_id.gaps:
            if g not in combined_gaps:
                combined_gaps.append(g)
        extra_id.gaps = combined_gaps
    else:
        extra_id.gaps = list(base_id.gaps)
    return projected, extra_id


def _library_query_preamble(context_path: str | None, game_format: str, season: str | None,
                            refuse_key: str) -> tuple:
    """Shared landscape/observed front door: contract-gate the build-context (a malformed context
    is refused, never half-used — external audit 2026-07-02), load it canonicalized, resolve the
    explicit season and the context-vs-CLI format mismatch warning.
    Returns (context, season, warns, rc); rc != 0 means the refusal was already printed."""
    if context_path:
        contract_errs = _check_contracts(None, context_path)
        _emit_contract_errs(contract_errs, "json")
        if contracts.fatal(contract_errs):
            print(i18n.t(refuse_key), file=sys.stderr)
            return None, season, [], 2
    context = _load_context(context_path) if context_path else None
    warns: list = []
    if context and context.format and context.format != game_format:
        warns.append(i18n.Msg('team_context_format_mismatch', ctx=context.format, cli=game_format))
    return context, season, warns, 0


def _library_scope(fmt: str, season: str | None = None, context=None) -> dict[str, Any]:
    """Real-team data scope for library consumers.

    `--season` is exact: it reads that season's file because the user asked for a labeled partition.
    Without an explicit season, current-rule data is consumed as one rule pool: sibling seasons under
    that rule contribute together while other rules stay out. A context that explicitly targets an
    old, non-current rule keeps the old exact-season behavior when it has a season label.
    """
    if season:
        return {"kind": "season", "season": season, "rule": environment.rule_for_season(season)}
    ctx_season = getattr(context, "season", None) if context else None
    ctx_rule = (getattr(context, "rule", None) if context else None) or environment.rule_for_season(ctx_season)
    if ctx_season and ctx_rule and ctx_rule != environment.CURRENT_RULE:
        return {"kind": "season", "season": ctx_season, "rule": ctx_rule}
    return {"kind": "rule", "rule": ctx_rule or environment.CURRENT_RULE}


def _scope_teams(fmt: str, scope: dict[str, Any], fresh: bool = False) -> list[dict[str, Any]]:
    if scope.get("kind") == "rule":
        loader = repset.load_teams_for_rule if fresh else repset.cached_teams_for_rule
        return loader(fmt, scope["rule"])
    loader = repset.load_teams if fresh else repset.cached_teams
    return loader(fmt, scope.get("season"))


def _scope_seasons(teams: list[dict[str, Any]], scope: dict[str, Any]) -> list[str]:
    seasons = repset.seasons_in(teams)
    if seasons:
        return seasons
    return [scope["season"]] if scope.get("kind") == "season" and scope.get("season") else []


def _scope_stamp(scope: dict[str, Any], teams: list[dict[str, Any]] | None = None,
                 context=None) -> tuple[dict, list[str]]:
    ctx_season = getattr(context, "season", None) if context else None
    ctx_rule = getattr(context, "rule", None) if context else None
    if scope.get("kind") == "rule":
        seasons = _scope_seasons(teams or [], scope)
        return environment.resolve(ctx_season, ctx_rule, data_rule=scope.get("rule"), data_seasons=seasons)
    return environment.resolve(ctx_season, ctx_rule,
                               data_season=scope.get("season"), data_rule=scope.get("rule"))


def _scope_query(scope: dict[str, Any], teams: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if scope.get("kind") == "rule":
        return {"season": None, "rule": scope.get("rule"),
                "data_seasons": _scope_seasons(teams or [], scope)}
    return {"season": scope.get("season"), "rule": scope.get("rule")}


def _library_copy_fn(fmt_battle: str, season: str | None = None, rule: str | None = None, *, comparison: bool = False):
    """The library-guardrail detector both gates share: verbatim joint-set / same-composition
    matches against the CURRENT partition. Returns None when the library is empty (nothing to
    match). Recomputed per run — overlap facts sit outside the receipt digest, so consumers must
    never trust a saved copy (transparency gate, user ruling 2026-07-03)."""
    lib = repset.cached_teams_for_rule(fmt_battle, rule) if rule else repset.cached_teams(fmt_battle, season)
    if not lib:
        return None
    ikey = (fmt_battle, season, rule, id(lib), len(lib))
    index = _COPY_INDEX_CACHE.get(ikey)
    if index is None:
        index = libsearch.library_copy_index(lib)
        _COPY_INDEX_CACHE[ikey] = index
    def lookup(team_c):
        result = libsearch.find_library_copies(team_c, index)
        if comparison:
            result = {**(result or {"verbatim_ids": [], "same_composition": 0}),
                      "composition_overlap": libsearch.library_composition_overlap(team_c, index)}
        return result
    return lookup


def _validate_json(team_c: dict, context) -> dict:
    """validate() as the JSON verdict both machine gates consume (errors pre-jsonified — the P5 and
    P6 copies had already drifted on that within one commit; self-audit 2026-07-03)."""
    r = validate(team_from_dict(team_c), context)
    return {"status": r.status, "valid": r.valid, "confidence": r.confidence,
            "errors": i18n.jsonify(list(r.errors)),
            # Unknown is a first-class legality verdict, not an empty-error mystery.  Preserve the
            # same skipped-check reasons and warnings exposed by the standalone validate command so
            # slate/checkpoint consumers can explain why certification was incomplete.
            "warnings": i18n.jsonify(list(r.warnings)),
            "skipped": i18n.jsonify(list(r.skipped)),
            "messages": r.message_details()}


def _emit_name_flags(flags: list[dict]) -> None:
    """Surface auto-corrected species typos to stderr (visible in every output mode, json stdout
    stays clean). validate/diagnose ALSO embed them in their json under `name_resolution`."""
    for line in _name_flag_lines(flags):
        print(line, file=sys.stderr)


def _name_flag_lines(flags: list[dict]) -> list[str]:
    """Human-facing did-you-mean lines for auto-corrected species typos (non-silent)."""
    return [i18n.t('team_name_corrected', frm=f["from"], to=f["to"],
                   distance=f.get("distance"), score=f.get("score")) for f in flags]


def _canon_map(names: list[str]) -> dict[str, str]:
    """query -> canonical species for every resolvable name, via the dex `resolve` bridge — batch +
    fuzzy + MEGA-COMPOSE + nicknames, ONE subprocess round-trip for any number of names — so a
    Chinese / alias / lightly-typo'd / `Mega喷火龙Y`-style entry resolves to the SAME canonical the
    team members are normalized to, including keep_mega's compositional Mega names.
    Unresolved/ambiguous names are simply absent (callers keep them verbatim: validate still flags
    them, a literal filter never over-matches, and resolve refuses to guess an ambiguous Mega); dex
    down -> empty map (honest degradation)."""
    names = [n for n in names if n]
    if not names:
        return {}
    try:
        recs = resolve_names(names, "pokemon", fuzzy=True)
    except DexUnavailable:
        return {}
    _emit_name_flags(query_identity.corrections({("pokemon", name): rec for name, rec in recs.items()}))
    return {n: r["canonical"] for n, r in recs.items() if r.get("ok") and r.get("canonical")}


def _normalize_nested(value: dict, surface: str):
    normalized, flags, errors = nested_names.normalize(value, surface, resolve_names)
    _emit_name_flags(flags)
    return normalized, flags, errors


def _nested_input(value: dict, surface: str) -> tuple[dict | None, list[dict]]:
    try:
        normalized, flags, errors = _normalize_nested(value, surface)
    except DexUnavailable as exc:
        emit_json({"ok": False, "query": surface, "error": {"code": "engine_unavailable", "message": str(exc)}})
        return None, []
    if errors:
        emit_json({"ok": False, "query": surface, "error": {
            "code": "bad_input", "message": "nested names must resolve before this operation",
            "details": {"schema": "nested_name_errors_v1", "entries": errors}}})
        return None, flags
    return normalized, flags


def _load_context(path: str):
    """load_context + `_canonicalize_context` (see there)."""
    return _canonicalize_context(load_context(path))


def _canonicalize_context(context):
    """Dex canonicalization of a BuildContext's species-referencing fields, so build-context hard
    constraints resolve symmetrically with the team's own members (`_load_team`).

    `avoid` is first split by dex kind (ONE strict item lookup — no fuzzy hijacking of a species
    typo): an item entry ("讲究围巾") used to masquerade as an unresolvable species and silently
    filter nothing. The branches are complementary — an item row without a canonical name falls
    through to the species side rather than vanishing from both buckets. Then owned/locked/prefer/
    keep_mega + the species side of avoid canonicalize in ONE batched resolve call (per-list wiring
    cost 5 subprocess round-trips per context load; audit 2026-07-02). The combined `avoid` stays
    populated for back-compat. Tactic/free-form fields (wants/exclude_tactics) are untouched — not
    species."""
    item_facts: dict = {}
    if context.avoid:
        try:
            item_facts = lookup_items(list(context.avoid))
        except DexUnavailable:
            pass                                       # dex down -> every entry stays species-side
    avoid_rest: list[str] = []
    context.avoid_items = []
    for n in context.avoid:
        f = item_facts.get(n) or {}
        if f.get("found") and f.get("name"):
            context.avoid_items.append(f["name"])
        else:
            avoid_rest.append(n)
    # keep_mega is a NAME; contracts refuses non-strings (E_TYPE), but guard here too — this loader
    # must never feed a non-string into subprocess argv (audit 2026-07-02: a legacy boolean crashed
    # every context-loading command).
    keep = [context.keep_mega] if isinstance(context.keep_mega, str) and context.keep_mega else []
    canon = _canon_map(context.owned + context.locked + context.prefer + context.avoid_soft
                       + avoid_rest + keep)
    context.owned = [canon.get(n, n) for n in context.owned]
    context.locked = [canon.get(n, n) for n in context.locked]
    context.prefer = [canon.get(n, n) for n in context.prefer]
    # best-effort: species entries canonicalize, item/free-text entries stay verbatim (soft — never
    # a mechanical filter, so no item split is needed here).
    context.avoid_soft = [canon.get(n, n) for n in context.avoid_soft]
    context.avoid_species = [canon.get(n, n) for n in avoid_rest]
    context.avoid = context.avoid_species + context.avoid_items
    if keep:
        context.keep_mega = canon.get(context.keep_mega, context.keep_mega)
    return context


_WATERMARK_CACHE: dict[tuple[str, str, str], dict[str, Any]] = {}


def _watermark_extras(season: str, rule: str, fmt: str | None) -> dict[str, Any]:
    """Best-effort cached source_fingerprints + oppcache calc_engine_digest for CLI 5-tuple provenance."""
    key = (season, rule, fmt or "all")
    cached = _WATERMARK_CACHE.get(key)
    if cached is not None:
        return dict(cached)
    out: dict[str, Any] = {}
    try:
        import hashlib
        import oppcache
        fmts = [fmt] if fmt in ("single", "double") else ["single", "double"]
        fps = {}
        for f in fmts:
            try:
                fps[f] = oppcache.source_fingerprints(f, rule, season)
            except Exception:
                pass
        if fps:
            out["source_fingerprints"] = fps
        try:
            auth = oppcache.calculation_authority()
            digest = hashlib.sha256(
                json.dumps(auth, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()[:16]
            out["calc_engine_digest"] = digest
            out["calc_engine_digest_scope"] = "oppcache"
        except Exception:
            pass
    except Exception:
        pass
    _WATERMARK_CACHE[key] = out
    return dict(out)


def _stamp(context, team=None) -> tuple[dict, list[str]]:
    """Environment stamp (+ mismatch warnings) for the current base; attached to every output.

    season/rule are taken from the build-context first, then the team-json itself (a team that
    declares its own season/rule must not be silently ignored — audit 2026-06-21), then default.
    When BOTH declare them and disagree, the context wins (it is the intent layer), but the team's
    overridden declaration is reported, never silently dropped (audit 2026-06-21).
    """
    ctx_season = getattr(context, "season", None) if context else None
    ctx_rule = getattr(context, "rule", None) if context else None
    team_season = getattr(team, "season", None) if team else None
    team_rule = getattr(team, "rule", None) if team else None
    stamp, warnings = environment.resolve(ctx_season or team_season, ctx_rule or team_rule)
    fmt = (getattr(context, "format", None) if context else None) or (getattr(team, "format", None) if team else None)
    stamp.update(_watermark_extras(stamp["season"], stamp["rule"], fmt))
    if ctx_season and team_season and ctx_season != team_season:
        warnings.append(i18n.Msg('team_season_mismatch', team_season=repr(team_season),
                               ctx_season=repr(ctx_season)))
    if ctx_rule and team_rule and ctx_rule != team_rule:
        warnings.append(i18n.Msg('team_rule_mismatch', team_rule=repr(team_rule),
                               ctx_rule=repr(ctx_rule)))
    return stamp, warnings


def _make_sets_fn(season: str | None = None, rule: str | None = None):
    """Memoized opponent-set batch resolver for one command run. Keyed by (name, fmt_) so a cross-format
    session (single-vs-double compare) never serves a single-format set for a double lookup."""
    sets_cache: dict[tuple[str, str | None], dict | None] = {}

    def sets_fn(names: list[str], fmt_: str | None) -> dict[str, dict | None]:
        missing = [n for n in names if (n, fmt_) not in sets_cache]
        if missing:
            resolved = sources.resolve_opponent_sets(missing, fmt_, season=season, rule=rule)
            sets_cache.update({(n, fmt_): v for n, v in resolved.items()})
        return {n: sets_cache.get((n, fmt_)) for n in names}

    return sets_fn


def _make_form_sets_fn(rule: str):
    """Tune queries one actual form; derive its joint sets before applying the cluster budget."""
    pools, cached = {}, {}

    def variants(species: str, fmt: str):
        key = (species, fmt)
        if key not in cached:
            if fmt not in pools:
                pools[fmt], _ = _cached_battle_view(fmt, repset.cached_teams_for_rule(fmt, rule))
            arches = {}
            def rep_fn(name, game_format, **kwargs):
                rows = repset.representative_sets_from_teams(name, game_format, pools[fmt]) or []
                arches.update({sources.variant_id(name, a.get("item"), a.get("ability")): a for a in rows})
                return rows
            rows = sources.resolve_opponent_variants(species, fmt, rule=rule, repset_fn=rep_fn)
            for row in rows:
                arch = arches.get(row.get("variant_id")) or {}
                for field in ("configuration_basis", "registration_modes", "registration_sample"):
                    if field in arch:
                        row[field] = arch[field]
                modes = arch.get("registration_modes") or []
                abilities = {m.get("ability") for m in modes if m.get("species") != species}
                if len(abilities) == 1 and None not in abilities and all(m.get("species") != species for m in modes):
                    row["base_ability"] = next(iter(abilities))
                if modes:
                    row["note"] = (row.get("note") or "") + " | " + query_identity.registration_note(arch)
            if not rows:
                fallback = metalink.canonical_attacker_set(species, fmt)
                if fallback:
                    identity = query_identity.Forms([{"species": species, "item": fallback.get("item")}])
                    if identity({"species": species, "item": fallback.get("item")}) == species:
                        rows = [fallback]
            cached[key] = rows
        return cached[key]
    return variants


def _make_variants_fn(season: str | None = None, rule: str | None = None):
    """Memoized per-species build resolver: every real (item,ability) build as a FULL opponent set.

    This is what turns a ranked species into one matrix column per build, so a cell names a concrete
    set on both sides instead of a species standing in for all of its builds."""
    cache: dict[tuple[str, str | None], list] = {}

    def variants_fn(species: str, fmt_: str | None) -> list:
        key = (species, fmt_)
        if key not in cache:
            try:
                cache[key] = sources.resolve_opponent_variants(
                    species, fmt_ or "single", season=season, rule=rule)
            except Exception:
                cache[key] = []
        return cache[key]

    return variants_fn


_DAMAGE_LRU_MAX = 16384
_DAMAGE_LRU_GEN: tuple[Any, ...] | None = None
_SHARED_DAMAGE_LRU: OrderedDict[str, dict[str, Any]] = OrderedDict()


def _shared_damage_cache() -> OrderedDict[str, dict[str, Any]] | None:
    """Generation-keyed bounded LRU shared across commands/sessions when default `ncplink` is unpatched."""
    global _DAMAGE_LRU_GEN
    import ncplink as _nl
    if getattr(_nl, "_run", None) is not getattr(_nl, "_ORIG_RUN_REF", None):
        return None
    try:
        js_st = _nl.NCP_CALC_JS.stat()
        res_dir = _nl._CALC_SCRIPTS / "script_res"
        res_sig = tuple(
            (p.name, p.stat().st_mtime_ns, p.stat().st_size)
            for p in sorted(res_dir.glob("*.js"))
        ) if res_dir.is_dir() else ()
    except OSError:
        return None
    gen = (str(_nl.NCP_CALC_PY), js_st.st_mtime_ns, js_st.st_size, res_sig)
    if _DAMAGE_LRU_GEN != gen:
        _DAMAGE_LRU_GEN = gen
        _SHARED_DAMAGE_LRU.clear()
    return _SHARED_DAMAGE_LRU


import ncplink as _ncplink_init  # noqa: E402
_ncplink_init._ORIG_RUN_REF = _ncplink_init._run  # type: ignore[attr-defined]


def _make_damage_fn(base_fn=damage_batch):
    """Content-keyed ncp damage-batch memo across a command/session/resident worker.

    Damage is a pure function of `(actors, move, field)` — season/rule independent and the actors
    already pin species/set — so the key is exact, never stale, and cross-format-safe. When using
    the unpatched default `damage_batch`, backed by a bounded 16,384-entry generation-verified LRU
    so sequential `review` -> `try` -> `tune` -> `select` calls reuse unchanged member x opponent
    calculations in memory without touching `ncplink.py`.
    """
    shared = _shared_damage_cache() if base_fn is damage_batch else None
    local_cache: dict[str, dict[str, Any]] = {}

    def _key(r: dict[str, Any]) -> str:
        return json.dumps({"attacker": r["attacker"], "defender": r["defender"],
                           "move": r["move"], "field": r.get("field") or {}},
                          sort_keys=True, ensure_ascii=False, separators=(",", ":"))

    def damage_fn(requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
        active_lru = _shared_damage_cache() if shared is not None else None
        store = active_lru if active_lru is not None else local_cache
        keys = [_key(r) for r in requests]
        misses: dict[str, dict[str, Any]] = {}
        for r, k in zip(requests, keys):
            if k in store:
                if active_lru is not None:
                    active_lru.move_to_end(k)
            elif k not in misses:
                misses[k] = r
        if misses:
            fresh = base_fn(list(misses.values()))
            for k, res in zip(misses.keys(), fresh):
                if isinstance(res, dict):
                    store[k] = res
                    if active_lru is not None:
                        active_lru.move_to_end(k)
                        while len(active_lru) > _DAMAGE_LRU_MAX:
                            active_lru.popitem(last=False)
                else:
                    store[k] = res
        out_list: list[Any] = []
        for idx, k in enumerate(keys):
            val = store.get(k)
            if isinstance(val, dict):
                item = dict(val)
                if "index" in item:
                    item["index"] = idx
                out_list.append(item)
            else:
                out_list.append(val)
        return out_list

    return damage_fn


def _check_contracts(team_path: str | None, context_path: str | None = None) -> list:
    """Run the executable I/O contract on the raw inputs (team and/or context) as written,
    before any normalization. Returns ContractErrors (team first, then context); [] when clean
    or when the team is non-JSON Showdown text. A malformed JSON file (syntax error, or a JSON
    array where an object is required) yields a FATAL error here so the caller refuses instead of
    crashing in the loader or misreading an array as Showdown text (audit 2026-06-21)."""
    raw_team, errs = _raw_json(team_path)
    if raw_team is not None:
        errs = errs + contracts.check_team(raw_team)
    if context_path:
        raw_ctx, ctx_errs = _raw_json(context_path, json_only=True)
        errs += ctx_errs
        if raw_ctx is not None:
            errs += contracts.check_context(raw_ctx)
    return errs


def _emit_contract_errs(errs: list, fmt: str) -> None:
    """Print contract errors (stderr for md, so they don't corrupt a JSON stdout payload)."""
    if errs:
        print(contracts.format_errors(errs), file=sys.stderr)


def _env_header(stamp: dict, warnings: list[str]) -> str:
    a = stamp.get("as_of") or {}
    line = (f"_{i18n.t('team_env')}: {stamp['season']} / {stamp['rule']} — "
            f"{i18n.t('team_env_dex')} {a.get('dex_built_at') or '?'}, "
            f"{i18n.t('team_env_meta')} {a.get('meta_updated_at') or '?'}_")
    ds = stamp.get("data_season")
    data_seasons = stamp.get("data_seasons")
    if data_seasons:
        ds_label = ", ".join(data_seasons) if data_seasons else "none"
        line += (f"\n_{i18n.t('team_data_partition')}: {ds_label} / "
                 f"{stamp.get('data_rule') or 'rule n/a'} (real-team library)_")
    elif ds is not None and ds != stamp["season"]:
        # The real-team data was served from a historical PARTITION, not the current base — label it
        # so the result is never read as current-season data (audit 2026-06-26).
        line += (f"\n_{i18n.t('team_data_partition')}: {ds} / "
                 f"{stamp.get('data_rule') or 'rule n/a'} (real-team library)_")
    if warnings:
        line += "\n" + "\n".join(f"> ⚠️ {w}" for w in warnings)
    return line


def _raw_json(source: Any, *, json_only: bool = False) -> tuple[Any, list]:
    """Parse raw file/inline/in-memory input for the executable contract before normalization."""
    if source is None or source == "":
        return None, []
    if isinstance(source, (dict, list, int, float, bool)):
        return source, []
    if not isinstance(source, str):
        return None, [contracts.ContractError(
            contracts.Code.TYPE, "", f"unsupported input type: {type(source).__name__}")]
    cleaned = source.lstrip("\ufeff")
    stripped = cleaned.lstrip()
    if "\n" in cleaned or (stripped.startswith(("{", "[")) and not Path(source).exists()):
        text = stripped
    else:
        try:
            text = Path(source).read_text(encoding="utf-8-sig").lstrip()
        except OSError as e:
            return None, [contracts.ContractError(
                contracts.Code.TYPE, "", i18n.Msg('ct_input_unreadable', path=source, e=e))]
    if not text.startswith(("{", "[")):
        if json_only:
            return None, [contracts.ContractError(
                contracts.Code.TYPE, "", "build-context must be a JSON object")]
        return None, []                       # Showdown paste — the loader handles it
    try:
        return json.loads(text), []
    except json.JSONDecodeError as e:
        return None, [contracts.ContractError(
            contracts.Code.TYPE, "",
            f"input is not valid JSON ({e.msg} at line {e.lineno} column {e.colno})")]


def cmd_parse(path: Any, fmt: str, game_format: str | None = None) -> int:
    if game_format not in (None, "single", "double"):
        print("parse needs --game-format single|double", file=sys.stderr)
        return 2
    if path == "-":
        path = sys.stdin.read()
        if not path.strip():
            print("parse: empty stdin", file=sys.stderr)
            return 2
    raw, errs = _raw_json(path)
    if raw is not None:
        errs = errs + contracts.check_team(raw)
    if errs:
        print(contracts.format_errors(errs), file=sys.stderr)
    if contracts.fatal(errs):
        return 1
    team, name_flags = _load_team(path)
    _emit_name_flags(name_flags)
    if game_format and team.format and game_format != team.format:
        print("parse format conflicts with the input team; use the same --game-format", file=sys.stderr)
        return 2
    team.format = game_format or team.format
    if fmt == "json":
        emit_json(team.to_dict())
    else:
        d = team.to_dict()
        print(i18n.t('team_parse_header', fmt=d.get('format') or 'format?', n=len(d['pokemon'])))
        for m in d["pokemon"]:
            mv = ", ".join(m.get("moves") or [])
            print(f"- {m['species']} @ {m.get('item') or '-'} | {m.get('ability') or '-'} | {mv}")
    return 0


def cmd_validate(path: Any, fmt: str, context_path: Any) -> int:
    # Contract check first: a malformed shape is more fundamental than legality. On a FATAL
    # contract error we must NOT call load_team — malformed input can make the loader throw
    # (audit 2026-06-21); report the contract failure and stop here instead.
    contract_errs = _check_contracts(path, context_path)
    if contracts.fatal(contract_errs):
        if fmt == "json":
            emit_json({"status": "invalid", "next_step": "fix contract errors and rerun validate", "valid": False, "confidence": "high",
                              "errors": [], "warnings": [], "skipped": [],
                              "contract": [e.to_dict() for e in contract_errs]})
        else:
            print(i18n.t('team_gate_status', verdict="invalid", next_step="fix contract errors and rerun validate"))
            print(contracts.format_errors(contract_errs))
            print("\n" + i18n.t('team_refuse_validate'))
        return 1
    team, name_flags = _load_team(path)
    _emit_name_flags(name_flags)
    context = _load_context(context_path) if context_path else None
    result = validate(team, context)
    stamp, env_warn = _stamp(context, team)
    next_step = ("continue with evaluated facts" if result.valid
                 else "resolve legality errors or skipped checks and rerun validate")
    if fmt == "json":
        out = {"status": result.status, "next_step": next_step, **result.to_dict()}
        out["contract"] = [e.to_dict() for e in contract_errs]
        out["environment"] = stamp
        if env_warn:
            out["warnings"] = out.get("warnings", []) + env_warn
        if name_flags:
            out["name_resolution"] = name_flags     # fuzzy species auto-corrections
        emit_json(out)
    else:
        print(i18n.t('team_gate_status', verdict=result.status, next_step=next_step))
        print(_env_header(stamp, env_warn))
        if contract_errs:
            print(contracts.format_errors(contract_errs))
            print()
        print(format_report(result))
    return 0 if result.valid else 1


class OpponentInputError(ValueError):
    def __init__(self, code: str, species: str, message: str):
        super().__init__(message)
        self.code, self.species = code, species


def _opponent_rows(opponents: dict, fmt: str, *, rule: str | None = None) -> list[dict]:
    import team_review
    errors = contracts.check_team(opponents)
    if contracts.fatal(errors) or not 1 <= len(opponents.get("pokemon") or []) <= 6:
        raise ValueError("opponents must be team-json with 1..6 members")
    if opponents.get("format") and opponents["format"] != fmt:
        raise ValueError("opponent format differs from the requested battle format")
    facts = lookup_pokemon([m["species"] for m in opponents["pokemon"]])
    registrations = []
    bare_forms = {}
    set_fields = {"item", "ability", "nature", "moves", "spread"}
    for member in opponents["pokemon"]:
        name = member["species"]
        fact = facts.get(name) or {}
        if set_fields.intersection(member):
            missing = team_review.requirements({"pokemon": [member]})[0]["missing_fields"]
            if missing:
                raise OpponentInputError("partial_opponent", name,
                    f"partial opponent set for {name}: provide {', '.join(missing)} or species only")
        elif fact.get("is_mega") and fact.get("required_item"):
            # A bare battle form constrains observed sets. Supply its required stone only
            # to the registration validator, keeping the user's input species-only.
            bare_forms[name] = fact.get("base_species") or name
            member = {**member, "item": fact["required_item"]}
        registrations.append(member)
    result = validate(team_from_dict({**opponents, "pokemon": registrations}))
    errors = [i18n.Msg(k, **kw).en() for k, kw in result._errors if k != "val_team_size"]
    if errors or result._skipped:
        raise OpponentInputError("illegal_opponents", "", "opponents are not verified legal: " + "; ".join(errors + result.skipped))
    items = lookup_items(sorted({m["item"] for m in opponents["pokemon"] if m.get("item")}))
    forms = sorted({form for item in items.values() for form in item.get("required_by") or []}
                   | set(bare_forms.values()))
    if forms:
        facts.update(lookup_pokemon(forms))
    variants = _make_variants_fn(rule=rule)
    rows = []
    for member in opponents["pokemon"]:
        row = {"pokemon_en": member["species"], "rank": None}
        name = member["species"]
        if name in bare_forms:
            base = bare_forms[name]
            host = (facts.get(base) or {}).get("name") or base
            candidates = variants(host, fmt)
            builds = [v for v in candidates if v.get("run_form") == name]
            if not builds:
                raise OpponentInputError("no_form_set", name, f"no observed opponent set for {name}")
            row["form_sets"] = [{**v, "is_modal": i == 0} for i, v in enumerate(builds)]
        elif set_fields.intersection(member):
            effective = effective_member(member, facts, items)
            actor = member_actor(effective)
            digest = hashlib.sha256(json.dumps(effective, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:24]
            row["stated_set"] = {"variant_id": "stated:" + digest,
                "species": member["species"], "run_form": effective["species"],
                **{k: actor[k] for k in ("ability", "item", "nature", "sps")}, "moves": member["moves"],
                "coverage": 1.0, "coverage_basis": "stated_configuration", "source": "stated",
                "confidence": "stated", "note": "Explicit hypothetical set; coverage is this stated scenario, not observed sample mass."}
        rows.append(row)
    return rows


def _make_meta_spread_fn(fmt_battle: str, rule_scope: str | None):
    """Fallback SP lookup for OTS field-bucket sets (moves/item/ability/nature known, SP missing).

    Prefers a real-team build matching the stated nature (`meta_nature_fallback`), then falls back
    to the modal observed build's spread (`meta_modal_fallback`). Never pretends to be stated SP.
    """
    sps_to_spread = {v: k for k, v in metalink.SPREAD_TO_SPS.items()}
    variants_fn = _make_variants_fn(rule=rule_scope)
    cache: dict[tuple[str, str | None], tuple[dict[str, int] | None, str | None]] = {}

    def _sps_dict_to_spread(sps: Any) -> dict[str, int] | None:
        if not isinstance(sps, dict):
            return None
        out = {sps_to_spread[k]: int(v or 0) for k, v in sps.items() if k in sps_to_spread}
        if any(v > 0 for v in out.values()):
            return out
        return None

    def _species_probes(sp: str) -> list[str]:
        probes = [sp]
        if sp.startswith("Mega "):
            base = sp[5:]
            for suf in (" X", " Y", " Z"):
                if base.endswith(suf):
                    base = base[:-len(suf)]
            if base and base not in probes:
                probes.append(base)
        return probes

    def lookup(species: str, nature: str | None) -> tuple[dict[str, int] | None, str | None]:
        key = (species, nature)
        if key in cache:
            return cache[key]
        for probe in _species_probes(species):
            try:
                builds = variants_fn(probe, fmt_battle) or []
            except Exception:
                builds = []
            if nature:
                for b in builds:
                    if str(b.get("nature") or "").casefold() == str(nature).casefold():
                        sp = _sps_dict_to_spread(b.get("sps"))
                        if sp:
                            cache[key] = (sp, "meta_nature_fallback")
                            return cache[key]
            for b in builds:
                sp = _sps_dict_to_spread(b.get("sps"))
                if sp:
                    cache[key] = (sp, "meta_modal_fallback")
                    return cache[key]
            try:
                modal = metalink.canonical_attacker_set(probe, fmt_battle)
                sp = _sps_dict_to_spread((modal or {}).get("sps"))
                if sp:
                    cache[key] = (sp, "meta_modal_fallback")
                    return cache[key]
            except Exception:
                pass
        cache[key] = (None, None)
        return cache[key]

    return lookup


def _load_field_pool(source: Any, fmt_battle: str) -> dict[str, Any]:
    """Read, normalize, and dex-canonicalize a FieldBucket from dict, inline JSON/text, or path."""
    raw_in: Any = source
    if isinstance(source, str):
        stripped = source.lstrip("\ufeff").strip()
        if "\n" not in source and not stripped.startswith("{") and Path(source).is_file():
            raw_in = Path(source).read_text(encoding="utf-8-sig")
    bucket = field_pool.normalize_bucket(raw_in, fmt_battle)
    canon_teams: list[dict[str, Any]] = []
    for tm in bucket["teams"]:
        raw_mons = tm["pokemon"]
        bare_flags = [m.get("spread_source") == "species_only" for m in raw_mons]
        src_tags = [m.get("spread_source") for m in raw_mons]
        team_obj = {"format": fmt_battle, "pokemon": deepcopy(raw_mons)}
        canon_dict, _ = _canon_team_json(team_obj)
        clean_mons: list[dict[str, Any]] = []
        for idx, cm in enumerate(canon_dict.get("pokemon") or []):
            if idx < len(bare_flags) and bare_flags[idx]:
                clean_mons.append({"species": cm["species"], "spread_source": "species_only"})
            else:
                if idx < len(src_tags) and src_tags[idx]:
                    cm["spread_source"] = src_tags[idx]
                clean_mons.append(cm)
        canon_teams.append({**tm, "pokemon": clean_mons})
    return {**bucket, "teams": canon_teams}


def _load_battle_scope(opponents_path, conditions_path, field_pool_source=None, fmt_battle: str | None = None):
    import battle_scope
    if opponents_path and field_pool_source is not None:
        raise ValueError("cannot specify both opponents and field_pool; choose one opponent scope")
    opponents = None
    if opponents_path:
        raw, errors = _raw_json(opponents_path, json_only=True)
        if raw is None or contracts.fatal(contracts.check_team(raw)):
            raise ValueError("opponents requires a valid team-json object")
        opponents, _ = _canon_team_json(raw)
        # Canonicalization supplies defaults. Keep omitted fields omitted so a bare species and
        # an explicit (possibly empty) partial set cannot collapse into the same scenario.
        for supplied, member in zip(raw["pokemon"], opponents["pokemon"]):
            for key in ("item", "ability", "nature", "moves", "spread"):
                if key not in supplied:
                    member.pop(key, None)
    fp_bucket = _load_field_pool(field_pool_source, fmt_battle) if (field_pool_source is not None and fmt_battle) else None
    field, _ = _raw_json(conditions_path, json_only=True) if conditions_path else ({}, [])
    if conditions_path and field is None:
        raise ValueError("conditions requires a JSON object")
    return {"opponents": opponents, "field_pool": fp_bucket, "conditions": battle_scope.conditions(field)}


def _ko_insights_mod():
    """Lazy import of sibling `pokemon-champions-meta/scripts/ko_insights.py` (graceful None if absent)."""
    meta_scripts = Path(__file__).resolve().parents[2] / "pokemon-champions-meta" / "scripts"
    if not (meta_scripts / "ko_insights.py").is_file():
        return None
    if str(meta_scripts) not in sys.path:
        sys.path.insert(0, str(meta_scripts))
    try:
        import ko_insights as _ki
        return _ki
    except Exception:
        return None


def _run_check_battery(team: Team, context, top_k: int, scope: dict | None = None, *,
                       include_ko_routing: bool = False) -> tuple[dict[str, Any], str]:
    """The ONE matchup battery both --with-check consumers (diagnose, select) need: a single ~top-K
    opponent ncp run + its check_coverage / members grid. Extracted so the two share ONE setup path (they
    were byte-for-byte twins). Raises the sibling-unavailable errors for each caller to disclose as a note.
    Returns (matchup result, battle format)."""
    top_k = normalize_top_k(top_k)
    fmt_battle = (context.format if context and context.format else None) or team.format
    stamp, _ = _stamp(context, team)
    rule = stamp.get("rule")
    scope = scope or {}
    fp_team_refs = None
    ko_doc = None
    ko_ranks: dict[str, int] = {}
    ko_mod = _ko_insights_mod() if include_ko_routing else None
    if scope.get("field_pool"):
        rows, fp_team_refs = field_pool.expand_bucket_to_opponent_rows(
            scope["field_pool"],
            meta_spread_fn=_make_meta_spread_fn(fmt_battle, rule),
            dex_fn=lookup_pokemon,
            item_fn=lookup_items,
        )
        opp_scope = "field_pool"
    elif scope.get("opponents"):
        rows = _opponent_rows(scope["opponents"], fmt_battle, rule=rule)
        opp_scope = "stated_roster"
    else:
        rows = usage_top_k(fmt_battle, top_k)
        opp_scope = "usage_top_k"
        if include_ko_routing and ko_mod is not None:
            try:
                ko_doc, ko_ranks = ko_mod.load_current_ko_and_ranks(fmt_battle, season=stamp.get("season"))
                if ko_doc:
                    team_sp = [m.species for m in team.pokemon if m.species]
                    already = {str(r.get("pokemon_en") or r.get("pokemon") or "") for r in rows}
                    extra = ko_mod.ko_routed_candidates(team_sp, ko_doc, ko_ranks, already, max_extra=6)
                    if extra:
                        rows = list(rows) + extra
            except Exception:
                ko_doc = None
    mres = run_matchup(team.to_dict(), rows, fmt=fmt_battle, dex_fn=lookup_pokemon,
                       sets_fn=_make_sets_fn(rule=rule), damage_fn=damage_batch, move_fn=lookup_moves,
                       variants_fn=_make_variants_fn(rule=rule), item_fn=lookup_items,
                       conditions=scope.get("conditions"))
    mres["opponent_scope"] = opp_scope
    if include_ko_routing and ko_mod is not None and ko_doc and isinstance(mres.get("check_coverage"), dict):
        try:
            team_sp = [m.species for m in team.pokemon if m.species]
            divs = ko_mod.ko_check_divergences(mres["check_coverage"], team_sp, ko_doc, ko_ranks)
            if divs:
                mres["check_coverage"]["ko_check_divergences"] = divs
        except Exception:
            pass
    if fp_team_refs is not None:
        mres["_field_pool_team_refs"] = fp_team_refs
    return mres, fmt_battle


def _diagnose_check_coverage(team: Team, context, top_k: int = 8) -> dict[str, object]:
    """Opt-in (--with-check) ncp-grounded CHECK coverage for the defense picture. `diagnose_defense`
    stays ncp-free (type-layer); this runs the matchup battery ONLY when asked and returns its
    check_coverage roll-up (wrapped for rendering). A note — never a crash — when a sibling is down;
    the type-layer defense facts stand on their own."""
    try:
        mres, fmt_battle = _run_check_battery(team, context, top_k, include_ko_routing=True)
        cov = mres.get("check_coverage")
        if not cov:
            return {"unavailable": i18n.Msg('chk_cov_none')}
        return {"format": fmt_battle, "top_k": top_k, "confidence": mres.get("confidence"),
                "check_coverage": cov,
                # the per-member cells behind the roll-up (offense/incoming/speed/check per
                # opponent) — consumers that render a clickable detail need the same facts
                # the matchup grid exposes; the roll-up alone cannot answer "why C0?"
                "members": mres.get("members"),
                "note": "opt-in ncp-grounded complement to the type-layer defense above (--with-check)"}
    except (NcpUnavailable, MetaUnavailable, DexUnavailable) as e:
        return {"unavailable": i18n.Msg('chk_cov_skipped', kind=type(e).__name__, e=e)}


def _select_check_grid(team: Team, context, top_k: int = 8, scope: dict | None = None):
    """Opt-in (--with-check) member x meta top-K CHECK grid for `select` to roll up PER LINEUP.

    Runs the matchup battery ONCE and returns its `members` grid (rows carrying each member's per-
    opponent `check`); selection then restricts that grid to each lineup — a pure set operation, no
    extra ncp per combo. Returns (grid, note) on success, (None, note) when a sibling is down — a
    disclosed note, never a crash: the enumeration facts stand on their own."""
    try:
        mres, fmt_battle = _run_check_battery(team, context, top_k, scope)
        grid = mres.get("members")
        if not grid or mres.get("check_coverage") is None:
            return None, {"unavailable": i18n.Msg('chk_cov_lineup_none')}
        return grid, {"format": fmt_battle, "top_k": mres.get("top_k"),
                      "conditions": (scope or {}).get("conditions"), "opponent_scope": mres.get("opponent_scope"),
                      "confidence": mres.get("confidence"),
                      "confidence_reason": mres.get("confidence_reason"),
                      **({"_field_pool_team_refs": mres["_field_pool_team_refs"]}
                         if "_field_pool_team_refs" in mres else {})}
    except (NcpUnavailable, MetaUnavailable, DexUnavailable) as e:
        return None, {"unavailable": i18n.Msg('chk_cov_lineup_skipped', kind=type(e).__name__, e=e)}


def _diagnostic_facts(team, context, aspect: str = "all") -> dict:
    facts = lookup_pokemon([m.species for m in team.pokemon if m.species])
    held = sorted({m.item for m in team.pokemon if m.item})
    if held:
        items = lookup_items(held)
        forms = sorted({form for item in items.values() for form in item.get("required_by") or []})
        if forms:
            facts.update(lookup_pokemon(forms))
    moves = lookup_moves(sorted({move for member in team.pokemon for move in member.moves})) if aspect in ("all", "offense", "speed") else {}
    result = {}
    if aspect in ("all", "defense"):
        result["defense"] = diagnose_defense(team, facts)
    if aspect in ("all", "offense"):
        result["offense"] = diagnose_offense(team, facts, moves, variance_averse=bool(context and context.variance_tolerance == "averse"))
    if aspect in ("all", "speed"):
        result["speed"] = diagnose_speed(team, facts, moves)
    if aspect in ("all", "roles"):
        result["roles"] = diagnose_roles(team, facts, rule=context.rule if context else None)
    return result


def cmd_diagnose(path: str, fmt: str, aspect: str, context_path: str | None = None,
                 with_check: bool = False, top_k: int = 8, focus_path: str | None = None) -> int:
    if focus_path:
        if fmt != "json" or aspect != "all":
            emit_json({"ok": False, "error": {"code": "bad_input",
                      "message": "diagnose --focus returns a coordinated review; use --format json and --aspect all"}})
            return 2
        return cmd_review(path, context_path, top_k=top_k, focus_path=focus_path)
    contract_errs = _check_contracts(path, context_path)
    _emit_contract_errs(contract_errs, fmt)
    if contracts.fatal(contract_errs):
        print(i18n.t('team_refuse_diagnose'), file=sys.stderr)
        return 2
    team, name_flags = _load_team(path)
    _emit_name_flags(name_flags)
    # variance_tolerance=averse flags the team's luck lines (offense). The optional context carries it;
    # no context = no flag (the luck-line FACT is surfaced regardless).
    context = _load_context(context_path) if context_path else None
    try:
        out = _diagnostic_facts(team, context, aspect)
    except DexUnavailable as e:
        print(i18n.t('team_dex_unavailable', e=e), file=sys.stderr)
        return 2
    if with_check and aspect in ("defense", "all"):
        out["check_coverage"] = _diagnose_check_coverage(team, context, top_k)
    stamp, env_warn = _stamp(None, team)
    if aspect in ("defense", "all"):
        ko_mod = _ko_insights_mod()
        fmt_battle = (context.format if context and context.format else None) or team.format
        if ko_mod is not None and fmt_battle in ("single", "double"):
            try:
                ko_doc, _ = ko_mod.load_current_ko_and_ranks(fmt_battle, season=stamp.get("season"))
                if ko_doc:
                    dp = ko_mod.team_death_profile([m.species for m in team.pokemon if m.species], ko_doc)
                    if dp and dp.get("available"):
                        out["observed_death_profile"] = dp
            except Exception:
                pass
    out["environment"] = stamp
    if env_warn:
        out["warnings"] = env_warn
    if name_flags:
        out["name_resolution"] = name_flags         # fuzzy species auto-corrections
    if fmt == "json":
        emit_json(canonical_spreads(out))
    else:
        print(_env_header(stamp, env_warn) + "\n")
        blocks = []
        if "defense" in out:
            blocks.append(format_defense_md(out["defense"]))
        if isinstance(out.get("check_coverage"), dict) and out["check_coverage"].get("check_coverage"):
            blocks.append(format_check_coverage_md(out["check_coverage"]))
        elif isinstance(out.get("check_coverage"), dict):
            blocks.append("_" + i18n.t('chk_cov_label') + " "
                          + str(out["check_coverage"].get("unavailable") or i18n.t('chk_cov_na')) + "_")
        if "offense" in out:
            blocks.append(format_offense_md(out["offense"]))
        if "speed" in out:
            blocks.append(format_speed_md(out["speed"]))
        if "roles" in out:
            blocks.append(format_roles_md(out["roles"]))
        print("\n\n".join(blocks))
    return 0


def cmd_speed_ladder(species, game_format, config, conditions, limit, opponent_ranges, fmt):
    """One rule pool and one numerical batch for a complete speed comparison."""
    def obj(value, path):
        if value is None or isinstance(value, dict):
            return value
        if not isinstance(value, str):
            raise speed_ladder.InputError(path, "expected a JSON object or its file path")
        try:
            raw = sys.stdin.read().lstrip("\ufeff") if value == "-" else (
                value.lstrip("\ufeff") if value.lstrip("\ufeff").lstrip().startswith("{") else Path(value).read_text(encoding="utf-8-sig"))
            result = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise speed_ladder.InputError(path, str(exc)) from exc
        if not isinstance(result, dict):
            raise speed_ladder.InputError(path, "expected a JSON object")
        return result
    try:
        if game_format not in ("single", "double"):
            raise speed_ladder.InputError("game_format", "--game-format single|double is required", code="unknown_format")
        limit = 20 if limit is None else limit
        if type(limit) is not int or limit < 1:
            raise speed_ladder.InputError("limit", "limit must be a positive integer")
        if config == "-" and conditions == "-":
            raise speed_ladder.InputError("conditions", "stdin can supply only one JSON object")
        config, conditions = obj(config, "set"), obj(conditions, "conditions")
        prepared = speed_ladder.prepare(species, config, conditions, resolve_names)
        stamp, warnings = _stamp(None, None)
        out = speed_ladder.ladder(species, game_format,
            repset.cached_teams_for_rule(game_format, stamp["rule"]), usage_top_k(game_format, limit),
            config=config, conditions=conditions, resolve_fn=resolve_names,
            dex_fn=lookup_pokemon, item_fn=lookup_items, meta_fn=metalink.canonical_attacker_sets,
            speed_fn=speed_batch, opponent_ranges=opponent_ranges, prepared=prepared)
    except speed_ladder.InputError as exc:
        emit_json(exc.result())
        return 0 if exc.code == "not_found" else 1
    except (DexUnavailable, MetaUnavailable, NcpUnavailable, OSError, RuntimeError) as exc:
        emit_json({"ok": False, "query": "speed-ladder", "error": {"code": "engine_unavailable", "message": str(exc)}})
        return 1
    out["environment"], out["query"]["limit"] = stamp, limit
    if warnings:
        out["warnings"] = warnings
    _emit_name_flags(out["name_resolution"])
    if fmt == "json":
        emit_json(out)
    else:
        print(speed_ladder.format_md(out))
    return 0


def cmd_tune(path: str, fmt: str, context_path: str | None) -> int:
    if not context_path:
        print(i18n.t('team_tune_needs_context'), file=sys.stderr)
        return 2
    # Contract-check BOTH inputs (the team is fed to the damage/speed math, not just the context).
    contract_errs = _check_contracts(path, context_path)
    _emit_contract_errs(contract_errs, fmt)
    if contracts.fatal(contract_errs):
        print(i18n.t('team_refuse_tune'), file=sys.stderr)
        return 2
    team, name_flags = _load_team(path)
    _emit_name_flags(name_flags)
    context = _load_context(context_path)
    if not context.benchmarks:
        print(i18n.t('team_no_benchmarks'), file=sys.stderr)
        return 2
    normalized, nested_flags = _nested_input({"benchmarks": context.benchmarks}, "context")
    if normalized is None:
        return 2
    context.benchmarks = normalized["benchmarks"]
    stamp, env_warn = _stamp(context, team)
    rule_scope = stamp.get("rule")
    # tune's defender/attacker set resolves through the M4 resolver too (real-team joint ⊕ meta spread),
    # so survive/kill cliffs tune against a real co-occurring set when the library has it (handoff §5.1).
    fmt_battle = context.format or team.format
    try:
        form_sets = _make_form_sets_fn(rule_scope)

        def meta_fn(species: str, fmt_: str | None) -> dict | None:
            rows = form_sets(species, fmt_ or fmt_battle)
            return rows[0] if rows else None

        out = run_tune(team.to_dict(), context.benchmarks, fmt=fmt_battle,
                       damage_fn=damage_vs, move_fn=lookup_moves, dex_fn=lookup_pokemon,
                       meta_fn=meta_fn, nature_dist_fn=nature_distribution,
                       locked=context.locked, damage_batch_fn=damage_batch, item_fn=lookup_items,
                       # The same retained observed builds as matchup/slate: one speed line per build,
                       # so Scarf and Mega configurations remain independently actionable.
                       archetypes_fn=form_sets)
    except NcpInputError as e:
        # The calculator ran but rejected a benchmark input (e.g. an off-roster Pokemon or unknown
        # move) — a parameter problem, NOT the skill being down. Say so, don't mislabel it.
        print(i18n.t('team_ncp_rejected_benchmark', e=e), file=sys.stderr)
        return 2
    except (DexUnavailable, NcpUnavailable) as e:
        print(i18n.t('team_sibling_unavailable', e=e), file=sys.stderr)
        return 2
    out["environment"] = stamp
    if name_flags or nested_flags:
        out["name_resolution"] = name_flags + nested_flags
    if env_warn:
        out["warnings"] = (out.get("warnings") or []) + env_warn
    if fmt == "json":
        emit_json(canonical_spreads(out))
    else:
        print(_env_header(stamp, env_warn) + "\n")
        print(format_tune_md(canonical_spreads(out)))
    return 0


def _review_evaluator(context_raw: dict, context, stamp: dict, fmt: str, top_k: int, focus: dict,
                      scope: dict | None = None):
    import team_review
    rows = None
    sets_fn, variants_fn = _make_sets_fn(rule=stamp.get("rule")), _make_variants_fn(rule=stamp.get("rule"))
    damage_fn = _make_damage_fn()
    scope = scope or {}

    def battery(value):
        nonlocal rows
        try:
            if rows is None:
                goals = [{"kind": "answer", "species": name} for name in focus.get("opponents") or []]
                base = _opponent_rows(scope["opponents"], fmt, rule=stamp.get("rule")) if scope.get("opponents") else usage_top_k(fmt, top_k)
                rows = target_rows(base, goals)
                opp_names = [r["pokemon_en"] for r in rows if isinstance(r, dict) and r.get("pokemon_en")]
                if opp_names:
                    try:
                        metalink._details_batch(opp_names, fmt)
                    except MetaUnavailable:
                        pass
            result = run_matchup(value, rows, fmt=fmt, dex_fn=lookup_pokemon, move_fn=lookup_moves,
                                 sets_fn=sets_fn, variants_fn=variants_fn, item_fn=lookup_items,
                                 damage_fn=damage_fn, conditions=scope.get("conditions"))
            result["opponent_scope"] = "stated_roster" if scope.get("opponents") else "usage_top_k"
            return result
        except (NcpUnavailable, MetaUnavailable, DexUnavailable) as exc:
            return {"unavailable": str(exc)}

    def selection(value, match, legality):
        return run_select(value, fmt=fmt, dex_fn=lookup_pokemon, item_fn=lookup_items,
                          legality_status=legality, keep_mega=context.keep_mega if context else None,
                          check_grid=match.get("members"), check_context={key: match.get(key) for key in
                          ("confidence", "confidence_reason", "top_k", "conditions", "opponent_scope")})

    def evaluate(value):
        result = team_review.review(value, context=context_raw or {}, environment=stamp,
            validate_fn=lambda t: _validate_json(t, context),
            diagnose_fn=lambda t: _diagnostic_facts(team_from_dict(t), context),
            matchup_fn=battery, select_fn=selection)
        result.update(top_k_requested=top_k, focus=focus, battle_scope=scope)
        result["targets"] = team_review.targets(result, focus)
        result["evidence_index"] = team_review.evidence(result)
        return result
    return evaluate


def cmd_tune_cell(path: Any) -> int:
    import tune_cell
    raw, _ = _raw_json(path, json_only=True)
    try:
        result = tune_cell.query(raw, dex_fn=lookup_pokemon,
                                 item_fn=lookup_items, threshold_fn=threshold.query,
                                 validate_fn=lambda t: _validate_json(t, None))
    except (ValueError, TypeError, KeyError, DexUnavailable, NcpUnavailable, counters.QueryError) as exc:
        emit_json({"ok": False, "query": "tune.from_cell", "error": {"code": "bad_input", "message": str(exc)}})
        return 2
    emit_json(canonical_spreads(result))
    return 0


def cmd_tune_frontier(path: Any, fmt: str = "json", *,
                      context_path: Any = None,
                      top_k: int | None = None,
                      opponents_path: Any = None,
                      conditions_path: Any = None,
                      field_pool_source: Any = None) -> int:
    import spread_frontier
    import speedlink

    raw, _ = _raw_json(path, json_only=True)
    if not isinstance(raw, dict):
        emit_json({"ok": False, "query": "tune.frontier", "error": {"code": "bad_input", "message": "frontier input must be a JSON object"}})
        return 2

    # Accept either a dedicated frontier spec ({team, member, ...}) or a bare team-json ({pokemon, ...}).
    if "team" in raw and isinstance(raw["team"], dict):
        spec = raw
        team_raw = deepcopy(spec["team"])
        allowed_spec_keys = {
            "team", "format", "member", "opponents", "top_k", "ko_tier",
            "survive_hits", "probability", "conditions", "speed_anchor",
            "scenarios", "include_multi_scenarios", "include_nature_branches",
            "locked", "all_opponent_moves", "preset", "field_pool",
        }
        unknown_spec = sorted(set(spec) - allowed_spec_keys)
        if unknown_spec:
            emit_json({"ok": False, "query": "tune.frontier", "error": {
                "code": "bad_input",
                "message": f"frontier spec has unsupported key(s): {', '.join(unknown_spec)}",
            }})
            return 2
    elif "pokemon" in raw:
        spec = {}
        team_raw = deepcopy(raw)
    else:
        emit_json({"ok": False, "query": "tune.frontier",
                   "error": {"code": "bad_input", "message": "frontier input must provide team or pokemon"}})
        return 2

    team_errs = contracts.check_team(team_raw)
    if contracts.fatal(team_errs):
        emit_json({"ok": False, "query": "tune.frontier",
                   "error": {"code": "bad_input", "message": "; ".join(str(e.message) for e in team_errs)}})
        return 2

    context = _load_context(context_path) if context_path else None
    team_obj = team_from_dict(team_raw)
    name_flags = canonicalize_species(team_obj)
    _emit_name_flags(name_flags)
    team_dict = team_obj.to_dict()

    fmt_battle = str(spec.get("format") or (context.format if context else None) or team_dict.get("format") or "double").lower()
    if fmt_battle not in ("single", "double"):
        emit_json({"ok": False, "query": "tune.frontier",
                   "error": {"code": "unknown_format", "message": f"unsupported format: {fmt_battle}"}})
        return 2
    team_dict["format"] = fmt_battle
    stamp, env_warn = _stamp(context, team_obj)
    rule_scope = stamp.get("rule")

    # Conditions: strictly validate spec.conditions and optional --conditions override
    raw_spec_conds = spec.get("conditions")
    if raw_spec_conds is not None and not isinstance(raw_spec_conds, dict):
        emit_json({"ok": False, "query": "tune.frontier.conditions",
                   "error": {"code": "bad_input", "message": "conditions must be a JSON object"}})
        return 2
    try:
        base_conds = spread_frontier.validate_frontier_conditions(raw_spec_conds, fmt_battle, path="conditions")
        if conditions_path is not None:
            raw_conds, _ = _raw_json(conditions_path, json_only=True)
            if not isinstance(raw_conds, dict):
                raise ValueError("conditions must be a JSON object")
            conds = spread_frontier._merge_scenario_conditions(base_conds, raw_conds, fmt_battle, path="conditions")
        else:
            conds = base_conds
        conds = {k: v for k, v in conds.items() if k != "format"}
    except ValueError as exc:
        emit_json({"ok": False, "query": "tune.frontier.conditions",
                   "error": {"code": "bad_input", "message": str(exc)}})
        return 2

    # Opponents: explicit spec.opponents / --opponents, field_pool bucket, or Top-K retained builds
    raw_opps = spec.get("opponents")
    raw_field_pool = field_pool_source if field_pool_source is not None else spec.get("field_pool")
    if (opponents_path is not None or raw_opps is not None) and raw_field_pool is not None:
        emit_json({"ok": False, "query": "tune.frontier",
                   "error": {"code": "bad_input", "message": "cannot specify both opponents and field_pool"}})
        return 2
    if opponents_path is not None:
        opp_doc, _ = _raw_json(opponents_path, json_only=True)
        if isinstance(opp_doc, dict) and isinstance(opp_doc.get("pokemon"), list):
            raw_opps = opp_doc["pokemon"]
        elif isinstance(opp_doc, list):
            raw_opps = opp_doc
        else:
            emit_json({"ok": False, "query": "tune.frontier.opponents",
                       "error": {"code": "bad_input", "message": "opponents must be a team-json object or member list"}})
            return 2

    fp_meta: dict[str, Any] | None = None
    if raw_field_pool is not None:
        try:
            fp_bucket = _load_field_pool(raw_field_pool, fmt_battle)
            fp_trunc: dict[str, Any] = {}
            raw_opps = field_pool.bucket_to_frontier_opponents(
                fp_bucket,
                meta_spread_fn=_make_meta_spread_fn(fmt_battle, rule_scope),
                max_opps=field_pool.FRONTIER_MAX_OPPS,
                meta_out=fp_trunc,
            )
            fp_meta = {
                "name": fp_bucket.get("name"),
                "source": fp_bucket.get("source"),
                "team_count": len(fp_bucket.get("teams") or []),
                "total_unique_opponents": fp_trunc.get("total_unique_opponents"),
                "truncated_from": fp_trunc.get("truncated_from"),
                "degraded_to_species_only": fp_trunc.get("degraded_to_species_only"),
                "meta_backfilled_count": fp_trunc.get("meta_backfilled_count"),
            }
        except (ValueError, TypeError) as exc:
            emit_json({"ok": False, "query": "tune.frontier.field_pool",
                       "error": {"code": "bad_input", "message": str(exc)}})
            return 2

    try:
        for bkey in ("include_multi_scenarios", "include_nature_branches", "all_opponent_moves"):
            bval = spec.get(bkey)
            if bval is not None and type(bval) is not bool:
                raise ValueError(f"{bkey} must be a boolean")
        raw_hits = spec.get("survive_hits", 1)
        if type(raw_hits) is not int or raw_hits not in (1, 2):
            raise ValueError("survive_hits must be 1 or 2")
        raw_ko_tier = spec.get("ko_tier", "ohko")
        if not isinstance(raw_ko_tier, str):
            raise ValueError("ko_tier must be 'ohko' or '2hko'")
        raw_prob = spec.get("probability", "guaranteed")
        if not isinstance(raw_prob, str):
            raise ValueError("probability must be a string")

        if raw_opps is not None:
            if not isinstance(raw_opps, list) or not raw_opps:
                raise ValueError("opponents must be a non-empty list")
            if not all(isinstance(o, dict) for o in raw_opps):
                raise ValueError("every opponent must be a JSON object")
            opp_team = team_from_dict({"format": fmt_battle, "pokemon": deepcopy(raw_opps)})
            canonicalize_species(opp_team)
            canonicalize_fields(opp_team)
            canon_opps = opp_team.to_dict()["pokemon"]
            # Preserve omitted fields so species-only vs partial sets stay distinct (same as _load_battle_scope).
            for supplied, member in zip(raw_opps, canon_opps):
                if "spread" not in supplied and "sps" not in supplied:
                    member.pop("spread", None)
                    member.pop("sps", None)
                elif "sps" in supplied and "spread" not in supplied:
                    member["sps"] = supplied["sps"]
                    member.pop("spread", None)
                for key in ("item", "ability", "nature", "moves"):
                    if key not in supplied:
                        member.pop(key, None)
                if "completeness" in supplied:
                    member["completeness"] = supplied["completeness"]
            needs_cache = any(
                not any(k in o and o[k] not in (None, "", []) for k in ("moves", "ability", "nature", "spread", "sps", "item"))
                for o in canon_opps
            )
            opp_cache = oppcache.load_cache(fmt_battle, rule_scope) if needs_cache else None
            pool, pool_summary = spread_frontier.pool_from_explicit_opponents(
                canon_opps, dex_fn=lookup_pokemon, item_fn=lookup_items, cache=opp_cache,
                skip_uncached_species=fp_meta is not None,
            )
            if fp_meta is not None:
                pool_summary["source"] = "field_pool"
                pool_summary["bucket_name"] = fp_meta["name"]
                pool_summary["bucket_team_count"] = fp_meta["team_count"]
                if fp_meta.get("truncated_from"):
                    pool_summary["truncated_from"] = fp_meta["truncated_from"]
                if fp_meta.get("degraded_to_species_only"):
                    pool_summary["degraded_to_species_only"] = fp_meta["degraded_to_species_only"]
                if fp_meta.get("meta_backfilled_count"):
                    pool_summary["meta_backfilled_count"] = fp_meta["meta_backfilled_count"]
        else:
            req_top_k = top_k if top_k is not None else spec.get("top_k", 15)
            eff_top_k = normalize_top_k(req_top_k)
            cache = oppcache.load_cache(fmt_battle, rule_scope)
            if cache is None:
                raise counters.QueryError("no current opponent cache for this format", code="not_found", query="tune.frontier")
            pool, pool_summary = spread_frontier.pool_from_cache(cache, top_k=eff_top_k)

        member_sel = spec.get("member")
        if isinstance(member_sel, str) and member_sel.strip():
            res = resolve_names([member_sel], "pokemon", fuzzy=False).get(member_sel) or {}
            if res.get("ok") and res.get("canonical"):
                member_sel = res["canonical"]

        raw_locked = spec.get("locked")
        if raw_locked is not None and (not isinstance(raw_locked, list) or not all(isinstance(x, str) for x in raw_locked)):
            raise ValueError("locked must be a list of species names")
        locked = list(raw_locked or [])
        if context and context.locked:
            locked.extend(context.locked)

        out = spread_frontier.scan_frontier(
            team_dict,
            member_sel,
            fmt=fmt_battle,
            opponent_pool=pool,
            pool_summary=pool_summary,
            conditions=conds,
            ko_tier=raw_ko_tier,
            survive_hits=raw_hits,
            probability=raw_prob,
            speed_anchor=spec.get("speed_anchor"),
            scenarios=spec.get("scenarios"),
            include_multi_scenarios=bool(spec.get("include_multi_scenarios", False)),
            include_nature_branches=bool(spec.get("include_nature_branches", False)),
            nature_dist_fn=nature_distribution,
            locked=locked,
            dex_fn=lookup_pokemon,
            move_fn=lookup_moves,
            item_fn=lookup_items,
            damage_batch_fn=_make_damage_fn(),
            speed_batch_fn=speedlink.speed_batch,
            all_opponent_moves=bool(spec.get("all_opponent_moves", False)),
            preset=spec.get("preset"),
        )
    except counters.QueryError as exc:
        emit_json({"ok": False, "query": exc.query, "error": {"code": exc.code, "message": str(exc)}})
        return 1
    except oppcache.StaleCacheError as exc:
        emit_json({"ok": False, "query": "tune.frontier", "error": {"code": "authority_mismatch", "message": str(exc)}})
        return 1
    except (ValueError, TypeError, KeyError, NcpInputError) as exc:
        emit_json({"ok": False, "query": "tune.frontier", "error": {"code": "bad_input", "message": str(exc)}})
        return 2
    except (DexUnavailable, NcpUnavailable) as exc:
        emit_json({"ok": False, "query": "tune.frontier", "error": {"code": "engine_unavailable", "message": str(exc)}})
        return 2

    out["environment"] = stamp
    if name_flags:
        out["name_resolution"] = name_flags
    if env_warn:
        out["warnings"] = (out.get("warnings") or []) + env_warn
    cleaned = canonical_spreads(out)
    if fmt == "json":
        emit_json(cleaned)
    else:
        print(_env_header(stamp, env_warn) + "\n")
        print(spread_frontier.format_frontier_md(cleaned))
    return 0


def cmd_review(path: Any, context_path: Any = None, *, top_k: int = 8,
               changes_path: Any = None, trial: bool = False,
               view: str = "summary", fail_on_verdict: bool = False, focus_path: Any = None,
               opponents_path: Any = None, conditions_path: Any = None) -> int:
    import team_review
    kind = "try" if trial else "review"

    def bad(message):
        emit_json({"ok": False, "query": kind, "error": {"code": "bad_input", "message": str(message)}})
        return 2

    errors = _check_contracts(path, context_path)
    if contracts.fatal(errors):
        return bad("; ".join(str(e.message) for e in errors))
    top_k = normalize_top_k(top_k)
    team, flags = _load_team(path)
    context_raw, _ = _raw_json(context_path, json_only=True) if context_path else ({}, [])
    context = _load_context(context_path) if context_path else None
    fmt = (context.format if context else None) or team.format
    if fmt not in {"single", "double"}:
        return bad("set team.format or context.format to single|double")
    if team.format and context and context.format and team.format != context.format:
        return bad("team and context battle formats disagree")
    stamp, warnings = _stamp(context, team)
    source = team.to_dict()
    try:
        scope = _load_battle_scope(opponents_path, conditions_path)
        if scope.get("opponents"):
            _opponent_rows(scope["opponents"], fmt, rule=stamp.get("rule"))
    except (ValueError, TypeError, DexUnavailable) as exc:
        return bad(exc)
    focus, _ = _raw_json(focus_path, json_only=True) if focus_path else ({}, [])
    try:
        team_review.check_focus(focus)
    except ValueError as exc:
        return bad(exc)
    focus, focus_flags = _nested_input(focus, "focus")
    if focus is None:
        return 2
    flags += focus_flags
    candidate, changes = None, None
    if trial:
        raw, errs = _raw_json(changes_path, json_only=True)
        if raw is None:
            return bad("try requires --changes with a JSON list of {slot,set}")
        try:
            tentative, _ = team_review.apply_changes(source, raw)
            errs = contracts.check_team(tentative)
            if contracts.fatal(errs):
                return bad("; ".join(str(e.message) for e in errs))
            normalized, nested_flags = _nested_input({"changes": raw}, "changes")
            if normalized is None:
                return 2
            flags += nested_flags
            candidate, changes = team_review.apply_changes(source, normalized["changes"])
            candidate, candidate_flags = _canon_team_json(candidate)
            flags += candidate_flags
            for row in changes:
                row["after"] = candidate["pokemon"][row["slot"]]
        except (ValueError, TypeError) as exc:
            return bad(exc)

    evaluate = _review_evaluator(context_raw or {}, context, stamp, fmt, top_k, focus, scope)
    try:
        before = evaluate(source)
        if trial:
            after = evaluate(candidate)
            result = {"kind": "try", "status": after["status"], "changes": changes,
                      "candidate_team": candidate, "before": before,
                      "after": after, "comparison": team_review.compare(before, after, changes),
                      "note": "Explicit copy edits only; original inputs remain untouched."}
        else:
            result = before
    except (DexUnavailable, MetaUnavailable, NcpUnavailable) as exc:
        emit_json({"ok": False, "query": kind, "error": {"code": "engine_unavailable", "message": str(exc)}})
        return 2
    result["name_resolution"] = flags
    result["warnings"] = warnings
    result["top_k_requested"] = top_k
    result = team_review.finalize(result)
    emit_json(result, view=view, projector=team_review.project)
    return 1 if fail_on_verdict and result["status"] != "ready" else 0


def _parse_selection_filters(
    *,
    filters: dict[str, Any] | None = None,
    require_no_c0: bool = False,
    must_cover: list[str] | None = None,
    require_member: list[Any] | None = None,
    active_mega: str | None = None,
) -> dict[str, Any] | None:
    """Assemble and dex-canonicalize declarative P3a selection filters."""
    raw: dict[str, Any] = dict(filters) if isinstance(filters, dict) else {}
    if filters is not None and not isinstance(filters, dict):
        raise ValueError("filters must be a JSON object")
    if require_no_c0:
        raw["require_no_c0"] = True
    if must_cover:
        raw["must_cover"] = list(raw.get("must_cover") or []) + list(must_cover)
    if require_member:
        parsed_req: list[int | str] = list(raw.get("require_member") or [])
        for item in require_member:
            if isinstance(item, str) and item.isdigit():
                parsed_req.append(int(item))
            else:
                parsed_req.append(item)
        raw["require_member"] = parsed_req
    if active_mega is not None:
        raw["active_mega"] = active_mega
    if not raw:
        return None
    # Canonicalize Pokemon names via dex when available (preserves slot ints and 'none').
    names_to_resolve: list[str] = []
    for key in ("must_cover", "require_member"):
        for v in (raw.get(key) or []):
            if isinstance(v, str) and v.strip():
                names_to_resolve.append(v.strip())
    am = raw.get("active_mega")
    if isinstance(am, str) and am.strip() and am.strip().casefold() != "none":
        names_to_resolve.append(am.strip())
    if names_to_resolve:
        try:
            resolved = resolve_names(list(dict.fromkeys(names_to_resolve)), "pokemon", fuzzy=True)
            canon = {q: r["canonical"] for q, r in resolved.items() if r.get("ok") and r.get("canonical")}
        except DexUnavailable:
            canon = {}
        if raw.get("must_cover"):
            raw["must_cover"] = [canon.get(v, v) if isinstance(v, str) else v for v in raw["must_cover"]]
        if raw.get("require_member"):
            raw["require_member"] = [canon.get(v, v) if isinstance(v, str) else v for v in raw["require_member"]]
        if isinstance(am, str) and am.strip().casefold() != "none":
            raw["active_mega"] = canon.get(am.strip(), am.strip())
    return raw


def cmd_select(path: str, fmt: str, context_path: str | None,
               with_check: bool = False, top_k: int = 8, opponents_path: str | None = None,
               conditions_path: str | None = None,
               filters: dict[str, Any] | None = None,
               require_no_c0: bool = False, must_cover: list[str] | None = None,
               require_member: list[Any] | None = None, active_mega: str | None = None,
               field_pool_source: Any = None) -> int:
    contract_errs = _check_contracts(path, context_path)
    _emit_contract_errs(contract_errs, fmt)
    if contracts.fatal(contract_errs):
        print(i18n.t('team_refuse_select'), file=sys.stderr)
        return 2
    team, name_flags = _load_team(path)
    _emit_name_flags(name_flags)
    context = _load_context(context_path) if context_path else None
    fmt_battle = (context.format if context and context.format else None) or team.format
    check_context = None
    try:
        scope = _load_battle_scope(opponents_path, conditions_path, field_pool_source, fmt_battle)
        sel_filters = _parse_selection_filters(
            filters=filters, require_no_c0=require_no_c0, must_cover=must_cover,
            require_member=require_member, active_mega=active_mega,
        )
    except (ValueError, TypeError, DexUnavailable) as exc:
        emit_json({"ok": False, "error": {"code": "bad_input", "message": str(exc)}})
        return 2
    needs_cov = bool(sel_filters and (sel_filters.get("require_no_c0") or sel_filters.get("must_cover")))
    with_check = with_check or bool(opponents_path or conditions_path or field_pool_source is not None or needs_cov)
    fp_team_refs = None
    try:
        # Selection enumerates picks of the REGISTERED team; it must not present them as "legal"
        # without a legality check. Validate first and attach the verdict so an invalid/unknown
        # team is flagged, not silently enumerated as if legal (audit 2026-06-21).
        legality = validate(team, context)
        # Opt-in per-lineup CHECK coverage (--with-check): one matchup battery, rolled up per combo as
        # OBJECTIVE facts (never a lineup ranking). Default off keeps `select` ncp-free (design §17).
        check_grid = None
        if with_check:
            check_grid, check_context = _select_check_grid(team, context, top_k, scope)
            if isinstance(check_context, dict):
                fp_team_refs = check_context.pop("_field_pool_team_refs", None)
        out = run_select(team.to_dict(), fmt=(context.format if context else None),
                         dex_fn=lookup_pokemon, item_fn=lookup_items,
                          legality_status=legality.status,
                          keep_mega=(context.keep_mega if context else None),
                          check_grid=check_grid, check_context=check_context,
                          filters=sel_filters)
        if scope.get("field_pool") and fp_team_refs and check_grid:
            out["field_plan"] = field_pool.summarize_field_selection(
                scope["field_pool"], fp_team_refs, out, check_grid,
            )
    except (DexUnavailable, ValueError) as e:
        print(i18n.t('team_sibling_dex_unavailable', e=e), file=sys.stderr)
        return 2
    stamp, env_warn = _stamp(context, team)
    out["environment"] = stamp
    out["legality"] = {"status": legality.status, "valid": legality.valid,
                       "confidence": legality.confidence, "errors": legality.errors}
    warns = list(env_warn)
    if legality.status != "valid":
        warns.append(f"registered team legality is '{legality.status}' (not certified valid) — "
                     "these pick subsets assume a legal team; resolve validation first.")
    if with_check and check_grid is None and check_context and check_context.get("unavailable"):
        warns.append(check_context["unavailable"])      # requested, but a sibling was down
    if warns:
        out["warnings"] = (out.get("warnings") or []) + warns
    if fmt == "json":
        emit_json(canonical_spreads(out))
    else:
        print(_env_header(stamp, env_warn) + "\n")
        if legality.status != "valid":
            print("> ⚠️ " + i18n.t("team_select_legality_warn", status=legality.status) + "\n")
        print(format_selection_md(out))
    return 0


def cmd_matchup(path: str, fmt: str, context_path: str | None, top_k: int,
                as_checks: bool = False, view: str = "full", opponents_path: str | None = None,
                conditions_path: str | None = None, with_selection: bool = False,
                selection_filters: dict[str, Any] | None = None,
                field_pool_source: Any = None) -> int:
    top_k = normalize_top_k(top_k)
    contract_errs = _check_contracts(path, context_path)
    _emit_contract_errs(contract_errs, fmt)
    if contracts.fatal(contract_errs):
        print(i18n.t('team_refuse_matchup'), file=sys.stderr)
        return 2
    team, name_flags = _load_team(path)
    _emit_name_flags(name_flags)
    context = _load_context(context_path) if context_path else None
    fmt_battle = (context.format if context and context.format else None) or team.format
    stamp, env_warn = _stamp(context, team)
    rule_scope = stamp.get("rule")
    fp_team_refs = None
    try:
        scope = _load_battle_scope(opponents_path, conditions_path, field_pool_source, fmt_battle)
        if scope.get("field_pool"):
            rows, fp_team_refs = field_pool.expand_bucket_to_opponent_rows(
                scope["field_pool"],
                meta_spread_fn=_make_meta_spread_fn(fmt_battle, rule_scope),
                dex_fn=lookup_pokemon,
                item_fn=lookup_items,
            )
            opp_scope = "field_pool"
        elif scope.get("opponents"):
            rows = _opponent_rows(scope["opponents"], fmt_battle, rule=rule_scope)
            opp_scope = "stated_roster"
        else:
            rows = usage_top_k(fmt_battle, top_k)
            opp_scope = "usage_top_k"
        sel_filters = _parse_selection_filters(filters=selection_filters) if selection_filters else None
    except OpponentInputError as exc:
        emit_json({"ok": False, "error": {"code": exc.code, "message": str(exc), "species": exc.species}})
        return 2
    except (ValueError, TypeError) as exc:
        emit_json({"ok": False, "error": {"code": "bad_input", "message": str(exc)}})
        return 2
    except MetaUnavailable as e:
        print(i18n.t('team_meta_unavailable_matchup', e=e), file=sys.stderr)
        return 2
    # Opponent sets resolve through the M4 resolver: the real-team JOINT set (ability/item/nature/moves)
    # ⊕ the meta modal SPREAD, in ONE batched meta call (handoff §5.1). With an empty real-team library
    # this is byte-identical to the bare meta path. Memoized so the no-ncp fallback reuses it.
    sets_fn = _make_sets_fn(rule=rule_scope)
    opp_names = [r["pokemon_en"] for r in rows if isinstance(r, dict) and r.get("pokemon_en")]
    if opp_names:
        try:
            metalink._details_batch(opp_names, fmt_battle)
        except MetaUnavailable:
            pass
    try:
        out = run_matchup(team.to_dict(), rows, fmt=fmt_battle, dex_fn=lookup_pokemon,
                          sets_fn=sets_fn, damage_fn=_make_damage_fn(), move_fn=lookup_moves,
                          item_fn=lookup_items, conditions=scope.get("conditions"),
                          # One column per real build (see _make_variants_fn).
                          variants_fn=_make_variants_fn(rule=rule_scope))
    except NcpUnavailable as e:
        out = run_matchup(team.to_dict(), rows, fmt=fmt_battle, dex_fn=lookup_pokemon,
                          sets_fn=sets_fn, damage_fn=None, move_fn=lookup_moves,
                          item_fn=lookup_items, conditions=scope.get("conditions"),
                          variants_fn=_make_variants_fn(rule=rule_scope))
        out["warnings"] = (out.get("warnings") or []) + [i18n.Msg('team_ncp_unavailable_damage_skipped', e=e)]
    except MetaUnavailable as e:
        print(i18n.t('team_sibling_meta_unavailable', e=e), file=sys.stderr)
        return 2
    except DexUnavailable as e:
        print(i18n.t('team_sibling_dex_unavailable', e=e), file=sys.stderr)
        return 2
    out["environment"] = stamp                          # stamp/env_warn computed above (before resolving)
    out["opponent_scope"] = opp_scope
    if scope.get("field_pool"):
        out["field_pool"] = {
            "name": scope["field_pool"].get("name"),
            "source": scope["field_pool"].get("source"),
            "format": scope["field_pool"].get("format"),
            "team_count": len(scope["field_pool"].get("teams") or []),
            "teams": [
                {
                    "id": t["id"],
                    "label": t["label"],
                    "weight": t["weight"],
                    "species": [m["species"] for m in t.get("pokemon") or []],
                }
                for t in (scope["field_pool"].get("teams") or [])
            ],
        }
    if with_selection and isinstance(out.get("members"), list):
        try:
            legality = validate(team, context)
            sel_ctx = {
                "format": fmt_battle, "top_k": out.get("top_k"),
                "conditions": scope.get("conditions"),
                "opponent_scope": out.get("opponent_scope"),
                "confidence": out.get("confidence"),
                "confidence_reason": out.get("confidence_reason"),
            }
            out["selection"] = run_select(
                team.to_dict(), fmt=fmt_battle, dex_fn=lookup_pokemon, item_fn=lookup_items,
                legality_status=legality.status,
                keep_mega=(context.keep_mega if context else None),
                check_grid=out["members"] if out.get("check_coverage") is not None else None,
                check_context=sel_ctx, filters=sel_filters,
            )
            if scope.get("field_pool") and fp_team_refs and out.get("check_coverage") is not None:
                out["field_plan"] = field_pool.summarize_field_selection(
                    scope["field_pool"], fp_team_refs, out["selection"], out["members"],
                )
        except (DexUnavailable, ValueError) as exc:
            emit_json({"ok": False, "error": {"code": "bad_input", "message": str(exc)}})
            return 2
    if env_warn:
        out["warnings"] = (out.get("warnings") or []) + env_warn
    if fmt == "json":
        emit_json(canonical_spreads(out), view=view, projector=project_matchup)
    else:
        print(_env_header(stamp, env_warn) + "\n")
        print(format_check_coverage_md(out) if as_checks else format_matchup_md(out))
    return 0


def cmd_replace(path: str, fmt: str, context_path: str | None,
                with_check: bool = False, top_k: int = MATCHUP_TOP_K_DEFAULT) -> int:
    """L3 replace-impact (M3): objective before/after diff of swapping one member for a candidate.
    No 'better/worse' verdict. Default stays ncp-free; opt-in --with-check shares one damage_fn memo."""
    contract_errs = _check_contracts(path, context_path)
    _emit_contract_errs(contract_errs, fmt)
    if contracts.fatal(contract_errs):
        print(i18n.t('team_refuse_replace'), file=sys.stderr)
        return 2
    team, name_flags = _load_team(path)
    _emit_name_flags(name_flags)
    context = _load_context(context_path) if context_path else None
    spec = context.replace if context else {}
    if not spec or not spec.get("member") or not spec.get("with"):
        print(i18n.t('team_replace_needs_context'), file=sys.stderr)
        return 2
    normalized, nested_flags = _nested_input({"replace": spec}, "context")
    if normalized is None:
        return 2
    spec = normalized["replace"]
    stamp, env_warn = _stamp(context, team)

    def _validate_after(after_dict: dict) -> dict:
        # Legality bottom-line: run the real validator on the prospective after-team (iron rule —
        # never present a diff on an illegal team as clean fact).
        r = validate(team_from_dict(after_dict), context)
        return {"status": r.status, "errors": r.errors_msg(), "warnings": r.warnings_msg()}

    check_compare_fn = None
    if with_check:
        import selection_duty
        eff_top_k = normalize_top_k(top_k)
        fmt_battle = (context.format if context and context.format else None) or team.format
        rule_scope = stamp.get("rule")

        def _compare_checks(before_dict: dict, after_dict: dict) -> dict:
            try:
                rows = usage_top_k(fmt_battle, eff_top_k)
                sets_fn = _make_sets_fn(rule=rule_scope)
                variants_fn = _make_variants_fn(rule=rule_scope)
                # Shared memo across before/after teams: unchanged 5 slots hit cache (0 extra NCP).
                damage_fn = _make_damage_fn()
                before_m = run_matchup(
                    before_dict, rows, fmt=fmt_battle, dex_fn=lookup_pokemon,
                    sets_fn=sets_fn, damage_fn=damage_fn, move_fn=lookup_moves,
                    variants_fn=variants_fn, item_fn=lookup_items,
                )
                after_m = run_matchup(
                    after_dict, rows, fmt=fmt_battle, dex_fn=lookup_pokemon,
                    sets_fn=sets_fn, damage_fn=damage_fn, move_fn=lookup_moves,
                    variants_fn=variants_fn, item_fn=lookup_items,
                )
                duty_diff = selection_duty.compare_slot_duty(
                    before_m.get("members"),
                    after_m.get("members"),
                    pick_size=4 if fmt_battle == "double" else 3,
                    before_coverage=before_m.get("check_coverage"),
                    after_coverage=after_m.get("check_coverage"),
                )
                return {
                    "slot_duty": duty_diff,
                    "check_context": {
                        "format": fmt_battle,
                        "top_k": eff_top_k,
                        "confidence": after_m.get("confidence"),
                        "before_calculation": before_m.get("calculation"),
                        "after_calculation": after_m.get("calculation"),
                    },
                }
            except (NcpUnavailable, MetaUnavailable, DexUnavailable) as e:
                return {"unavailable": str(e)}

        check_compare_fn = _compare_checks

    try:
        out = run_replace(team.to_dict(), spec["member"], spec["with"],
                          dex_fn=lookup_pokemon, move_fn=lookup_moves, item_fn=lookup_items,
                          validate_fn=_validate_after, check_compare_fn=check_compare_fn)
    except DexUnavailable as e:
        print(i18n.t('team_sibling_dex_unavailable', e=e), file=sys.stderr)
        return 2
    out["environment"] = stamp
    if name_flags or nested_flags:
        out["name_resolution"] = name_flags + nested_flags
    if env_warn:
        out["warnings"] = (out.get("warnings") or []) + env_warn
    if fmt == "json":
        emit_json(canonical_spreads(out))
    else:
        print(_env_header(stamp, env_warn) + "\n")
        print(format_replace_impact_md(out))
    return 0


def cmd_fill(path: str, fmt: str, context_path: str | None, trial_slot: int | None = None) -> int:
    """L3 candidate retrieval (M3): given a structured `need` (build-context), return the candidate
    pool in multiple explicit views. No composite score / single best pick."""
    contract_errs = _check_contracts(path, context_path)
    _emit_contract_errs(contract_errs, fmt)
    if contracts.fatal(contract_errs):
        print(i18n.t('team_refuse_fill'), file=sys.stderr)
        return 2
    team, name_flags = _load_team(path)
    _emit_name_flags(name_flags)
    context = _load_context(context_path) if context_path else None
    if not context or not context.need:
        print(i18n.t('team_fill_needs_context'), file=sys.stderr)
        return 2
    if context.need.get("answer"):
        normalized, _ = _nested_input({"need": context.need}, "context")
        if normalized is None:
            return 2
        context.need = normalized["need"]
    fmt_battle = (context.format if context.format else None) or team.format
    stamp, env_warn = _stamp(context, team)
    rule_scope = stamp.get("rule")
    try:
        answer_cache = None
        if context.need.get("answer"):
            if rule_scope != environment.CURRENT_RULE:
                raise counters.QueryError("answer uses only the current validated opponent cache", query="fill.answer")
            answer_cache = oppcache.load_cache(fmt_battle, rule_scope)
            if answer_cache is None:
                raise counters.QueryError("no current opponent cache for this format", code="not_found", query="fill.answer")
        retained = team.to_dict()
        if trial_slot is not None:
            if type(trial_slot) is not int or not 0 <= trial_slot < len(retained["pokemon"]):
                raise ValueError("slot must identify an existing zero-based member")
            retained["pokemon"] = [m for i, m in enumerate(retained["pokemon"]) if i != trial_slot]
        out = run_fill(retained, context.need, fmt=fmt_battle,
                       dex_fn=lookup_pokemon, ranking_fn=usage_top_k, repset_fn=repset.load_teams,
                       move_fn=lookup_moves, item_fn=lookup_items,
                       rule=rule_scope, owned=context.owned, owned_only=context.owned_only,
                       avoid=context.avoid_species, locked=context.locked,
                       avoid_items=context.avoid_items,
                       meta_conformance=context.meta_conformance, answer_cache=answer_cache,
                       defer_min_speed=trial_slot is not None)
        if trial_slot is not None:
            import fill_trials
            import team_review
            def structural_review(value):
                return team_review.review(value, context={"format": fmt_battle}, environment=stamp,
                    validate_fn=lambda t: _validate_json(t, context),
                    diagnose_fn=lambda t: _diagnostic_facts(team_from_dict(t), context),
                    matchup_fn=lambda t: {"unavailable": "structural-only candidate query"},
                    select_fn=lambda *args: None)
            out = fill_trials.attach(out, team.to_dict(), trial_slot, dex_fn=lookup_pokemon,
                                     move_fn=lookup_moves, review_fn=structural_review)
    except (counters.QueryError, oppcache.StaleCacheError, ValueError) as exc:
        emit_json({"ok": False, "query": "fill.answer", "error": {"code": "bad_input", "message": str(exc)}})
        return 2
    except MetaUnavailable as e:
        print(i18n.t('team_meta_unavailable_fill', e=e), file=sys.stderr)
        return 2
    except DexUnavailable as e:
        print(i18n.t('team_sibling_dex_unavailable', e=e), file=sys.stderr)
        return 2
    out["environment"] = stamp
    if env_warn:
        out["warnings"] = (out.get("warnings") or []) + env_warn
    if fmt == "json":
        emit_json(canonical_spreads(out))
    else:
        print(_env_header(stamp, env_warn) + "\n")
        print(format_fill_md(out))
    return 0


def cmd_landscape(fmt: str, game_format: str | None, season: str | None, context_path: Any,
                  species_filter: list[str] | None, max_cores: int | None,
                  aspects: list[str] | None = None, no_cache: bool = False,
                  population_scope: str | None = None) -> int:
    """Structural distributions over one format's real-team library."""
    if population_scope not in (None, "high"):
        emit_json({"ok": False, "query": "landscape", "error": {
            "code": "bad_input", "message": "landscape accepts --scope high only; omit it for the ordinary library scope"}})
        return 1
    aspects = [a for a in (aspects or []) if a]
    bad_aspects = sorted(set(aspects) - set(landscape.ASPECTS))
    if bad_aspects:
        print(i18n.t('team_landscape_bad_aspect', bad=", ".join(bad_aspects),
                     allowed=", ".join(landscape.ASPECTS)), file=sys.stderr)
        return 2
    if game_format not in ("single", "double"):
        print(i18n.t('team_landscape_needs_format'), file=sys.stderr)
        return 2
    if max_cores is not None and (type(max_cores) is not int or max_cores < 0):
        print("landscape --limit must be a non-negative integer", file=sys.stderr)
        return 2
    context, season, warns, rc = _library_query_preamble(
        context_path, game_format, season, 'team_refuse_landscape')
    if rc:
        return rc
    raw_filter = list(species_filter or [])
    order = "common_first"
    if context:
        raw_filter += [s for s in (context.locked + context.prefer) if s]
        if context.meta_conformance == "off_meta":
            order = "rare_first"
    filter_members: list[dict] = []
    seen_filters: set[tuple] = set()
    for name in raw_filter:
        resolved, item_filter, fwarns = _canonicalize_repset_species(name, game_format)
        warns += fwarns
        key = (resolved, item_filter)
        if key not in seen_filters:
            seen_filters.add(key)
            filter_members.append({"species": resolved, "item": item_filter})
    scope = _library_scope(game_format, season, context)
    if population_scope == "high" and (season or scope.get("kind") != "rule"
                                        or scope.get("rule") != environment.CURRENT_RULE):
        emit_json({"ok": False, "query": "landscape", "error": {
            "code": "bad_input", "message": "landscape --scope high describes native current-rule records; an explicit season or another rule conflicts"}})
        return 1

    population = None
    try:
        if population_scope == "high":
            teams = repset.load_teams_for_rule(game_format, scope["rule"], native_only=True)
            teams, population = landscape.high_sample(teams)
        else:
            teams = _scope_teams(game_format, scope, True)
    except OSError as exc:
        emit_json({"ok": False, "query": "landscape", "error": {"code": "authority_mismatch", "message": str(exc)}})
        return 1
    options = {"format": game_format, "scope": scope, "filter_members": filter_members, "order": order,
               "max_cores": max_cores if max_cores is not None else landscape.MAX_CORES, "aspects": aspects}
    if population is not None:
        options["population"] = population

    def compute():
        dex_fn, move_fn, item_fn = _dex_fact_fns(teams, {f["species"] for f in filter_members})
        result = run_landscape(teams, fmt=game_format, dex_fn=dex_fn, move_fn=move_fn, item_fn=item_fn,
                               filter_members=filter_members, order=order, max_cores=options["max_cores"], aspects=aspects)
        if population is not None:
            result["population"] = population
            result["notes"].append(
                "High-performance STRUCTURAL sample: native current-rule shipped records passing "
                "Top Meta's performance criteria. Counts are library records, NOT unique players "
                "or Top Meta counting units: public rows lack cross-partition identity and may omit "
                "qualifying achievements from other source observations. Unknown performance is "
                "excluded; no fallback to the ordinary library. Structural "
                "distributions use all eligible records; species filters narrow observed_cores only.")
        return result

    try:
        out, cache_info = landscape.cached_landscape(
            repset.data_dir(), game_format, options, compute, enabled=not no_cache)
    except OSError as exc:
        emit_json({"ok": False, "query": "landscape", "error": {"code": "authority_mismatch", "message": str(exc)}})
        return 1
    except DexUnavailable as e:
        print(i18n.t('team_sibling_dex_unavailable', e=e), file=sys.stderr)
        return 2
    out["cache"] = cache_info
    stamp, env_warn = _scope_stamp(scope, teams, context)
    out["environment"] = stamp
    out["query"] = {"game_format": game_format, **_scope_query(scope, teams),
                    "filter": (out.get("core_basis") or {}).get("filter") or [], "order": order,
                    "aspects": aspects}
    if population_scope is not None:
        out["query"]["scope"] = population_scope
    if env_warn or warns:
        out["warnings"] = list(env_warn) + warns
    if fmt == "json":
        emit_json(out)
    else:
        print(_env_header(stamp, list(env_warn) + warns) + "\n")
        print(landscape.format_landscape_md(out))
    return 0


def _fallback_fn(game_format: str, rule: str | None, current_teams: list[dict]):
    """frame's fallback-ladder input: the fallback table's recipe for an anchor no current-rule team
    carries, resolved into the evidence pool frame computes over. Older-rule partitions load through
    the same process cache as the rule pool. No table for this rule (not built yet, or a historical
    scope) -> None, and frame falls to its generic rung."""
    import fallback_frames

    def resolve(filter_members: list[dict]) -> dict | None:
        table = fallback_frames.load_table(game_format, rule) if rule else None
        if not table or len(filter_members) != 1:
            return None
        f = filter_members[0]
        entries = []
        for key, recipe in (table.get("anchors") or {}).items():
            species, sep, item = key.partition("|")
            if sep and species:
                entries.append(({"species": species, "item": item or None}, recipe))
        identities = query_identity.Forms([f] + [entry for entry, _ in entries])
        wanted = identities(f)
        matches = [recipe for entry, recipe in entries
                   if wanted is not None and identities(entry) == wanted]
        # Legacy table keys are species|item. Only equivalent actual forms may share a recipe;
        # conflicting recipes remain unavailable rather than choosing an unrelated evidence pool.
        recipe = matches[0] if matches and all(r == matches[0] for r in matches) else None
        if not recipe:
            return None
        pool, _ = query_identity.battle_view(current_teams)
        resolved = fallback_frames.resolve(
            recipe, fmt=game_format, rule=rule, current_teams=pool,
            load_season=lambda season: repset.cached_teams(game_format, season))
        if resolved and resolved["source"] == "history":
            # frame's fact tables are prefetched over the species/moves/items the current library
            # uses; an older pool can carry ones it does not, which would otherwise profile blind.
            try:
                resolved["fact_fns"] = _dex_fact_fns(resolved["pool"], {f["species"]})
            except DexUnavailable:
                return None
        return resolved
    return resolve


def _seen_teams(path: str | None, fmt: str | None) -> list[list[str]]:
    if path is None:
        return []
    value, errors = _raw_json(path, json_only=True)
    if value is None:
        raise ValueError("cannot read seen-teams JSON")
    teams = value.get("teams") if isinstance(value, dict) and "teams" in value else value
    teams = teams if isinstance(teams, list) else [teams]
    canonical = []
    for raw in teams:
        if contracts.fatal(contracts.check_team(raw)):
            raise ValueError("seen-teams must contain team-json objects, singly or in a list/teams wrapper")
        if raw.get("format") not in (None, fmt):
            raise ValueError("seen-teams battle format differs from this query")
        doc, flags = _canon_team_json(raw)
        _emit_name_flags(flags)
        canonical.append(doc)
    forms = query_identity.Forms(query_identity.members(canonical))
    result = []
    for doc in canonical:
        row = []
        for member in doc["pokemon"]:
            if not (forms.facts.get(member["species"]) or {}).get("found"):
                raise ValueError("seen-teams contains an unresolved species")
            if member.get("item") and not (forms.items.get(member["item"]) or {}).get("found"):
                raise ValueError("seen-teams contains an unresolved item")
            form = forms(member)
            if not form:
                raise ValueError("seen-teams has an unproved battle-form identity")
            row.append(form)
        result.append(row)
    return result


def cmd_frame(fmt: str, game_format: str | None, season: str | None, context_path: Any = None,
              species_filter: list[str] | None = None, draw: int | None = None,
              seed: int | None = None, seen_teams_path: Any = None) -> int:
    """Return data-grounded real-team skeletons for the given format and optional constraints/species."""
    try:
        diversity.validate(draw, seed, seen=seen_teams_path is not None)
        shown = _seen_teams(seen_teams_path, game_format)
    except (ValueError, DexUnavailable) as exc:
        emit_json({"kind": "frame", "refused": {"code": "bad_diversity_input", "reason": str(exc)}})
        return 2
    if game_format not in ("single", "double"):
        print(i18n.t('team_frame_needs_format'), file=sys.stderr)
        return 2
    context, season, warns, rc = _library_query_preamble(
        context_path, game_format, season, 'team_refuse_frame')
    if rc:
        return rc
    raw_filter = list(species_filter or [])
    if context:
        raw_filter += [s for s in (context.locked + context.prefer) if s]
    order = "rare_first" if (context and context.meta_conformance == "off_meta") else "common_first"
    filter_members: list[dict] = []
    seen_filters: set[tuple] = set()
    for name in raw_filter:
        resolved, item_filter, fwarns = _canonicalize_repset_species(name, game_format)
        warns += fwarns
        key = (resolved, item_filter)
        if key not in seen_filters:
            seen_filters.add(key)
            filter_members.append({"species": resolved, "item": item_filter})
    scope = _library_scope(game_format, season, context)
    teams = _scope_teams(game_format, scope)
    try:
        dex_fn, move_fn, item_fn = _dex_fact_fns(teams, {f["species"] for f in filter_members})
    except DexUnavailable as e:
        print(i18n.t('team_sibling_dex_unavailable', e=e), file=sys.stderr)
        return 2
    out = frame.frame_from_teams(teams, fmt=game_format, dex_fn=dex_fn, move_fn=move_fn,
                                 item_fn=item_fn, filter_members=filter_members, order=order,
                                 fallback_fn=_fallback_fn(game_format, scope.get("rule"), teams),
                                 profile_cache=_get_frame_profile_cache())
    out = canonical_spreads(out)
    if draw is not None:
        from mega import form_base_species
        names = {c["species"] for s in out["skeletons"] for c in s.get("core_candidates") or [] if c.get("species")}
        names.update(n for row in shown for n in row)
        facts = lookup_pokemon(sorted(names))
        out["draw"] = diversity.draw_frames(out["skeletons"], draw, seed, shown,
            group_fn=lambda name: form_base_species(name, facts.get(name)) or name)
    stamp2, env_warn = _scope_stamp(scope, teams, context)
    out["environment"] = stamp2
    if env_warn or warns:
        out["warnings"] = list(env_warn) + warns
    if fmt == "json":
        return _emit_gate(out)
    else:
        status = _gate_status(out)
        print(i18n.t('team_gate_status', verdict=status['verdict'], next_step=status['next_step']))
        print(_env_header(stamp2, list(env_warn) + warns) + "\n")
        print(frame.format_frame_md(out))
    return 0


def cmd_observed(fmt: str, game_format: str | None, season: str | None, context_path: str | None,
                 species_filter: list[str] | None, order: str | None, limit: int | None,
                 seed: int | None = None, seen_teams_path: str | None = None) -> int:
    """UEP P7: observed-team retrieval — the AI-facing evidence table over the real-team library.
    Constraints ride the build-context (locked/prefer/owned/avoid, dex-canonicalized) plus ad-hoc
    --species; rows carry explicit overlap counts, the provenance evidence tier, performance fact
    tags and structural signals (profile vocabulary, computed for the returned page only).
    JSON only (AI-facing evidence, like slate/answer-audit)."""
    try:
        diversity.validate(seed=seed, seen=seen_teams_path is not None, order=order)
        shown = _seen_teams(seen_teams_path, game_format)
    except (ValueError, DexUnavailable) as exc:
        emit_json({"ok": False, "query": "observed", "error": {"code": "bad_diversity_input", "message": str(exc)}})
        return 2
    if game_format not in ("single", "double"):
        # Same enum-gate as cmd_landscape: the session path has no argparse `choices=`, so
        # an off-vocabulary game_format must refuse loudly, not return a silent rc=0 empty page that
        # reads as "no observed teams" (audit 2026-07-06).
        print(i18n.t('team_observed_needs_format'), file=sys.stderr)
        return 2
    if limit is not None and limit < 0:
        print(i18n.t('team_observed_bad_limit', limit=limit), file=sys.stderr)
        return 2
    context, season, warns, rc = _library_query_preamble(
        context_path, game_format, season, 'team_refuse_observed')
    if rc:
        return rc
    constraints: dict[str, Any] = {}
    if context:
        constraints = {"locked": context.locked, "prefer": context.prefer,
                       "owned": context.owned, "avoid_species": context.avoid_species,
                       "avoid_items": context.avoid_items, "owned_only": context.owned_only}
    name_flags = []
    if species_filter:
        # Resolution failures are NEVER silent (landscape parity): an unresolved alias or a dex
        # outage must read as a name problem, not as "the library has no such species"
        # (self-audit 2026-07-03).
        names = [s for s in species_filter if s]
        try:
            recs = resolve_names(names, "pokemon", fuzzy=True)
            canon = {q: r["canonical"] for q, r in recs.items()
                     if r.get("ok") and r.get("canonical")}
            name_flags = query_identity.corrections({("pokemon", q): r for q, r in recs.items()})
            for miss in [n for n in names if n not in canon]:
                warns.append(i18n.Msg('team_dex_unresolved_library', species=repr(miss)))
        except DexUnavailable:
            canon = {}
            warns.append(i18n.Msg('team_dex_down_query_library'))
        constraints["species"] = [canon.get(s, s) for s in names]
    scope = _library_scope(game_format, season, context)
    teams = _scope_teams(game_format, scope)
    if not teams:
        # an empty partition usually means a season typo — a well-formed zero-row table with no
        # signal would read as "no evidence exists" (self-audit 2026-07-03).
        warns.append(i18n.Msg('team_observed_empty_partition',
                              season=scope.get("season") or ",".join(_scope_seasons(teams, scope)) or scope.get("rule"),
                              fmt=game_format))

    def profile_batch_fn(page: list[dict]) -> list[dict]:
        try:
            dex_fn, move_fn, item_fn = _dex_fact_fns(page)
        except DexUnavailable:
            return []                                  # honest degrade: rows ship without signals
        return [team_profile.profile(t, dex_fn=dex_fn, move_fn=move_fn, item_fn=item_fn)
                for t in page]

    extra = [{"species": name} for key in ("locked", "prefer", "species", "avoid_species")
             for name in constraints.get(key) or []]
    try:
        identities = query_identity.Forms(query_identity.members(teams, extra))
    except DexUnavailable as exc:
        emit_json({"ok": False, "query": "observed", "error": {"code": "engine_unavailable", "message": str(exc)}})
        return 1
    if any(not (identities.facts.get(m["species"]) or {}).get("found") for m in extra):
        emit_json({"ok": False, "query": "observed", "error": {"code": "unknown_pokemon",
                   "message": "one or more battle-form constraints could not be resolved; no retrieval was performed"}})
        return 1
    out = observed.retrieve(teams, fmt=game_format, constraints=constraints,
                            profile_batch_fn=profile_batch_fn, order=order,
                            limit=(limit if limit is not None else 10), identity_fn=identities, shown=shown, seed=seed)
    out["identity_gaps"] = identities.gaps
    if name_flags:
        out["name_resolution"] = name_flags
    stamp, env_warn = _scope_stamp(scope, teams, context)
    out["environment"] = stamp
    out.update(_scope_query(scope, teams))
    if env_warn or warns:
        out["warnings"] = list(env_warn) + warns
    emit_json(out)
    return 0


def _topmeta_ingame(game_format: str) -> dict:
    """The in-game snapshot through the meta CLI (ranking + every detail row in one batch), panel
    names resolved through the dex in one strict batch per kind."""
    rc, raw = metalink._meta_run(["ranking", "--format", game_format, "--limit", "1000",
                                  "--output", "json"])
    if rc != 0 or not raw.strip():
        raise MetaUnavailable("meta ranking query failed")
    ranking = json.loads(raw)
    names = [r["pokemon_en"] for r in ranking.get("rows") or [] if r.get("pokemon_en")]
    details = [d for d in metalink._details_batch(names, game_format).values() if d]

    def resolve_batch(kind: str, values: list[str]) -> dict[str, str | None]:
        rows = resolve_names(values, kind, fuzzy=False) if values else {}
        return {v: (r.get("canonical") if r.get("ok") else None) for v, r in rows.items()}

    return topmeta.ingame_from_meta(ranking, details, resolve_batch)


def cmd_topmeta(game_format: str | None, scope: str | None, species: list[str] | None) -> int:
    """Top Meta: one scope of the shipped table joined with the in-game snapshot (JSON only)."""
    scope = scope or "season"
    if game_format not in ("single", "double") or scope not in topmeta.SCOPES:
        emit_json({"ok": False, "query": "topmeta", "error": {
            "code": "bad_input", "message": "topmeta needs --game-format single|double and "
                                            "--scope season|rule|high"}})
        return 2
    rule = environment.CURRENT_RULE
    table = topmeta.load_table(game_format, rule)
    if table is None:
        emit_json({"ok": False, "query": "topmeta", "error": {
            "code": "not_found",
            "message": f"no Top Meta table for {rule}/{game_format}"}})
        return 0
    try:
        ingame = _topmeta_ingame(game_format)
    except (MetaUnavailable, ValueError) as exc:
        emit_json({"ok": False, "query": "topmeta", "error": {
            "code": "engine_unavailable", "message": str(exc)}})
        return 1
    records = None
    if species:
        resolved = resolve_names(list(dict.fromkeys(species)), "pokemon", fuzzy=True)
        records = [{"query": name, **(resolved.get(name) or {})} for name in species]
    wanted, queries = topmeta.resolve_queries(table, scope, records, ingame)
    out = topmeta.compare(table, scope, ingame, species=wanted)
    out["data_granularity"] = "species_aggregate"
    if records is not None:
        out["queries"] = queries
    out["environment"], _ = environment.resolve(data_rule=rule, data_seasons=out["partitions"])
    emit_json(out)
    return 1 if any((q.get("error") or {}).get("code") == "unsupported_mechanic" for q in queries) else 0


def cmd_type_matchup(attack_type: str | None, pokemon: str | None,
                     types: list[str] | None, ability: str | None) -> int:
    try:
        result = team_facts.type_matchup(attack_type=attack_type, pokemon=pokemon, types=types,
                                         ability=ability, resolve_fn=resolve_names,
                                         pokemon_fn=lookup_pokemon)
    except team_facts.FactInputError as exc:
        emit_json(exc.result)
        return 0 if exc.result["error"]["code"] == "not_found" else 1
    except DexUnavailable as exc:
        emit_json({"ok": False, "query": "type-matchup",
                   "error": {"code": "engine_unavailable", "message": str(exc)}})
        return 1
    emit_json(result)
    return 0


def cmd_rules_facts() -> int:
    try:
        result = team_facts.rules_facts()
    except (rules.UnsupportedRulesetError, RuntimeError) as exc:
        emit_json({"ok": False, "query": "rules-facts",
                   "error": {"code": "authority_mismatch", "message": str(exc)}})
        return 1
    emit_json(result)
    return 0


def cmd_slate_evaluate(path: Any, fmt: str, top_k: int, frame_output_path: Any = None,
                       view: str = "full", fail_on_verdict: bool = False) -> int:
    """Multi-candidate batch evaluation: cheap legality/structure funnel + survivor matchup battery."""
    if view not in ("full", "summary", "brief"):
        print(i18n.t("team_slate_bad_view", got=view), file=sys.stderr)
        return 2
    top_k = normalize_top_k(top_k)
    raw, errs = _raw_json(path, json_only=True)
    if raw is None:
        _emit_contract_errs(errs, fmt)
        return 2
    shape_err = slate_shape_error(raw)
    if shape_err:
        _emit_gate({"kind": "slate-evaluate", "refused": shape_err})
        print(i18n.t('team_slate_refused', code=shape_err["code"]), file=sys.stderr)
        return 2
    ctx_raw = raw.get("context") if isinstance(raw.get("context"), dict) else {}
    ctx_errs = contracts.check_context(ctx_raw)
    _emit_contract_errs(ctx_errs, fmt)
    if contracts.fatal(ctx_errs):
        print(i18n.t('team_refuse_slate'), file=sys.stderr)
        return 2
    context = _canonicalize_context(context_from_dict(ctx_raw))
    stamp, env_warn = _stamp(context, None)

    def check_team_fn(team: dict) -> list:
        return [e.to_dict() for e in contracts.check_team(team)]

    def validate_fn(team_c: dict) -> dict:
        return _validate_json(team_c, context)

    def profile_fn(team_c: dict) -> dict:
        return team_profile.profile(team_c, dex_fn=lookup_pokemon,
                                    move_fn=lookup_moves, item_fn=lookup_items)

    normalized_goals, goal_flags = _nested_input({"goals": context.goals}, "context")
    if normalized_goals is None:
        return 2
    constraints_ctx = {"locked": context.locked, "avoid_species": context.avoid_species,
                       "avoid_items": context.avoid_items, "avoid_soft": context.avoid_soft,
                       "prefer": context.prefer, "owned_only": context.owned_only,
                       "goals": normalized_goals["goals"]}
    fmt_battle = context.format or next(
        (t.get("format") for t in raw.get("teams", []) if isinstance(t, dict) and t.get("format")),
        None)
    if not fmt_battle:
        print(i18n.t('team_slate_needs_battle_format'), file=sys.stderr)
        return 2
    rule_scope = stamp.get("rule")
    rows_cache: list = []
    sets_fn = _make_sets_fn(rule=rule_scope)
    variants_fn = _make_variants_fn(rule=rule_scope)
    damage_fn = _make_damage_fn()

    def matchup_fn(team_c: dict) -> dict | None:
        try:
            if not rows_cache:
                rows_cache.extend(target_rows(usage_top_k(fmt_battle, top_k), constraints_ctx["goals"]))
                opp_names = [r["pokemon_en"] for r in rows_cache if isinstance(r, dict) and r.get("pokemon_en")]
                if opp_names:
                    try:
                        metalink._details_batch(opp_names, fmt_battle)
                    except MetaUnavailable:
                        pass
            result = run_matchup(team_c, rows_cache, fmt=fmt_battle, dex_fn=lookup_pokemon,
                               sets_fn=sets_fn, damage_fn=damage_fn, move_fn=lookup_moves,
                               variants_fn=variants_fn, item_fn=lookup_items)
            result["opponent_scope"] = {
                "ranking_top_k_requested": top_k,
                "explicit_answer_targets": [g["species"] for g in constraints_ctx["goals"] if g["kind"] == "answer"],
                "additional_unranked_targets": [r["pokemon_en"] for r in rows_cache if r.get("rank") is None],
                "note": "Battery count includes the union of ranking rows and explicit answer targets; no usage rank is invented."}
            return result
        except (NcpUnavailable, MetaUnavailable, DexUnavailable):
            return None

    def selection_fn(team_c: dict, matchup_result: dict | None,
                     legality_status: str | None) -> dict:
        mres = matchup_result if isinstance(matchup_result, dict) else {}
        check_grid = mres.get("members") if isinstance(mres.get("members"), list) else None
        check_context = ({"confidence": mres.get("confidence"),
                          "confidence_reason": mres.get("confidence_reason"),
                          "top_k": mres.get("top_k")}
                         if check_grid is not None else None)
        return run_select(
            team_c, fmt=fmt_battle, dex_fn=lookup_pokemon, item_fn=lookup_items,
            legality_status=legality_status, keep_mega=context.keep_mega,
            check_grid=check_grid, check_context=check_context)

    frame_output = None
    repset_fn = None
    if frame_output_path is not None:
        frame_output, ferrs = _raw_json(frame_output_path, json_only=True)
        if frame_output is None:
            _emit_contract_errs(ferrs, fmt)
            return 2

        _repset_fn_cache: dict[str, list[dict]] = {}
        _repset_pool: list[dict] | None = None

        def repset_fn(species: str) -> list[dict]:
            nonlocal _repset_pool
            if species in _repset_fn_cache:
                return _repset_fn_cache[species]
            resolved, item_filter, _ = _canonicalize_repset_species(species, fmt_battle)
            try:
                if _repset_pool is None:
                    teams = repset.cached_teams_for_rule(fmt_battle, rule_scope)
                    _repset_pool, _ = _cached_battle_view(fmt_battle, teams)
                reps = repset.representative_sets_from_teams(resolved, fmt_battle, _repset_pool, item=item_filter)
            except (OSError, json.JSONDecodeError):
                return []
            out_cl: list[dict] = []
            for r in reps:
                cl = r.get("cluster")
                if cl:
                    out_cl.append(cl)
                elif r.get("item") is not None or r.get("ability") is not None:
                    out_cl.append({"item": r.get("item"), "ability": r.get("ability")})
            _repset_fn_cache[species] = out_cl
            return out_cl

    try:
        out = run_slate(raw, check_team_fn=check_team_fn,
                        validate_fn=validate_fn, profile_fn=profile_fn, matchup_fn=matchup_fn,
                        selection_fn=selection_fn,
                        canon_team_fn=_canon_team_json, battle_team_fn=_battle_team_view,
                        canon_binding_fn=lambda b: _normalize_nested(b, "binding"),
                        constraints_ctx=constraints_ctx,
                        fmt=fmt_battle,
                        library_copy_fn=_library_copy_fn(fmt_battle, rule=rule_scope, comparison=True),
                        frame_output=frame_output, repset_fn=repset_fn)
    except DexUnavailable as e:
        print(i18n.t('team_sibling_dex_unavailable', e=e), file=sys.stderr)
        return 2
    if out.get("refused"):
        _emit_gate(out)
        print(i18n.t('team_slate_refused', code=out["refused"]["code"]), file=sys.stderr)
        return 2
    out["environment"] = stamp
    if goal_flags:
        out["goal_name_resolution"] = goal_flags
    if env_warn:
        out["warnings"] = env_warn
    return _emit_gate(out, fail_on_verdict, view)


def _as_list(v):
    """Session-spec list coercion: a bare string must not be iterated into characters."""
    return [v] if isinstance(v, str) else v


_SESSION_NEG_VERDICTS = {"needs_input", "no_frames", "no_survivors", "pause", "fail", "refused"}


def _result_failed(result: Any) -> bool:
    return isinstance(result, dict) and (
        result.get("ok") is False or bool(result.get("refused"))
        or result.get("pass") is False or result.get("verdict") in _SESSION_NEG_VERDICTS
    )


def _resolve_session_refs(value: Any, prior_results: list[dict[str, Any]]) -> Any:
    """Resolve backward-only `{\"$ref\": \"/0/result/...\"}` JSON Pointers in memory."""
    if isinstance(value, dict):
        if "$ref" in value:
            if len(value) != 1 or not isinstance(value["$ref"], str) or not value["$ref"].startswith("/"):
                raise ValueError("malformed $ref pointer; expected {\"$ref\": \"/<index>/result/...\"}")
            raw_parts = value["$ref"].split("/")[1:]
            if any(seg.count("~") != seg.count("~0") + seg.count("~1") for seg in raw_parts):
                raise ValueError(f"invalid JSON Pointer escape in {value['$ref']!r}")
            parts = [seg.replace("~1", "/").replace("~0", "~") for seg in raw_parts]
            if not parts or not parts[0].isdigit() or (len(parts[0]) > 1 and parts[0].startswith("0")):
                raise ValueError(f"invalid $ref step index in {value['$ref']!r}")
            step_idx = int(parts[0])
            if step_idx < 0 or step_idx >= len(prior_results):
                raise ValueError(f"$ref {value['$ref']!r} must reference an earlier completed step")
            step = prior_results[step_idx]
            if step.get("error") or step.get("rc", 1) != 0 or _result_failed(step.get("result")):
                raise ValueError(f"dependency {step_idx} failed ({value['$ref']!r})")
            cur: Any = step
            for seg in parts[1:]:
                if isinstance(cur, dict) and seg in cur:
                    cur = cur[seg]
                elif isinstance(cur, list) and seg.isdigit() and not (len(seg) > 1 and seg.startswith("0")) and int(seg) < len(cur):
                    cur = cur[int(seg)]
                else:
                    raise ValueError(f"$ref {value['$ref']!r} could not resolve segment {seg!r}")
            return deepcopy(cur)
        return {k: _resolve_session_refs(v, prior_results) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_session_refs(v, prior_results) for v in value]
    return value


def _is_disk_path(v: Any) -> bool:
    return isinstance(v, str) and bool(v) and "\n" not in v and not v.lstrip().startswith(("{", "["))


def _dispatch_session_op(cmd: dict) -> int:
    """Run one operator inside a session in memory, always as json. Returns its exit code."""
    op = cmd.get("op")
    op = op.replace("_", "-") if isinstance(op, str) else op
    if op == "team-code":
        op = "code"
    if op not in COMMAND_OPTIONS:
        raise ValueError(f"unknown session op: {op!r}")
    allowed = (COMMAND_OPTIONS[op] - {"matchup_view", "slate_view"}) | {"op"}
    file_ops = {
        "review", "try", "parse", "validate", "diagnose", "tune", "scenario", "threshold",
        "select", "matchup", "fill", "replace", "slate-evaluate", "code", "image-ocr", "bring-sheet",
    }
    allowed |= {"file"} if op in file_ops else set()
    allowed |= {"images"} if op == "image-ocr" else set()
    allowed |= {"format"} if "game_format" in COMMAND_OPTIONS[op] else set()
    allowed |= {"species"} if op in {"repset", "speed-ladder", "counters", "ko-scan"} else set()
    allowed |= {"view"} if op in {"matchup", "slate-evaluate"} else set()
    allowed |= {"filters"} if op == "select" else set()
    allowed |= {"with_selection", "selection_filters"} if op == "matchup" else set()
    allowed |= {"max_cores"} if op == "landscape" else set()
    allowed |= {"team_id", "id"} if op == "show" else set()
    bad = sorted(set(cmd) - allowed)
    if bad:
        raise ValueError(f"{op} does not consume session fields: {', '.join(bad)}; see team.py schema")
    for field in ("fail_on_verdict", "no_cache", "opponent_ranges", "from_cell", "frontier", "cache_only", "with_selection", "require_no_c0"):
        if field in cmd and not isinstance(cmd[field], bool):
            raise ValueError(f"{field} must be a boolean")
    _sel_filters = cmd.get("filters") if isinstance(cmd.get("filters"), dict) else {}
    _has_cov_filter = bool(cmd.get("require_no_c0") or cmd.get("must_cover")
                           or _sel_filters.get("require_no_c0") or _sel_filters.get("must_cover"))
    if op in {"diagnose", "select", "replace"} and "top_k" in cmd and not (
        any(cmd.get(k) for k in ("with_check", "focus", "opponents", "field_pool", "conditions")) or _has_cov_filter
    ):
        raise ValueError("top_k needs with_check:true for diagnose/select/replace")
    f = cmd.get("file")
    ctx = cmd.get("context")
    strict = cmd.get("fail_on_verdict") is True
    if op in ("review", "try"):
        return cmd_review(f, ctx, top_k=normalize_top_k(cmd.get("top_k")), changes_path=cmd.get("changes"),
                          trial=op == "try", view=cmd.get("view", "summary"), fail_on_verdict=strict,
                          focus_path=cmd.get("focus"), opponents_path=cmd.get("opponents"), conditions_path=cmd.get("conditions"))
    if op == "frame":
        return cmd_frame("json", cmd.get("game_format") or cmd.get("format"), cmd.get("season"),
                         ctx, _as_list(cmd.get("species")), cmd.get("draw"), cmd.get("seed"), cmd.get("seen_teams"))
    if op == "slate-evaluate":
        return cmd_slate_evaluate(f, "json", normalize_top_k(cmd.get("top_k")), cmd.get("frame_output"),
                                  view=cmd.get("view", "full"), fail_on_verdict=strict)
    if op == "vocab":
        return cmd_vocab("json")
    if op == "observed":
        lim = cmd.get("limit")
        return cmd_observed("json", cmd.get("game_format") or cmd.get("format"), cmd.get("season"),
                            ctx, _as_list(cmd.get("species")), cmd.get("order"),
                            int(lim) if lim is not None else None, cmd.get("seed"), cmd.get("seen_teams"))
    if op == "landscape":
        if "max_cores" in cmd and "limit" in cmd and cmd["max_cores"] != cmd["limit"]:
            raise ValueError("conflicting landscape max_cores and limit; use one")
        mc = cmd.get("max_cores", cmd.get("limit"))
        return cmd_landscape("json", cmd.get("game_format") or cmd.get("format"),
                             cmd.get("season"), ctx, _as_list(cmd.get("species")),
                             mc, _as_list(cmd.get("aspects")), no_cache=cmd.get("no_cache") is True,
                             population_scope=cmd.get("scope"))
    if op == "parse":
        return cmd_parse(f, "json", cmd.get("game_format") or cmd.get("format"))
    if op == "validate":
        return cmd_validate(f, "json", ctx)
    if op == "diagnose":
        return cmd_diagnose(f, "json", cmd.get("aspect", "all"), ctx,
                            with_check=bool(cmd.get("with_check")),
                            top_k=normalize_top_k(cmd.get("top_k")), focus_path=cmd.get("focus"))
    if op == "tune":
        if cmd.get("from_cell") and cmd.get("frontier"):
            raise ValueError("tune accepts from_cell OR frontier, not both")
        if cmd.get("from_cell"):
            if ctx:
                raise ValueError("tune from_cell reads context from its bound report; omit context")
            return cmd_tune_cell(f)
        if cmd.get("frontier"):
            tk = normalize_top_k(cmd.get("top_k")) if "top_k" in cmd and cmd.get("top_k") is not None else None
            return cmd_tune_frontier(f, "json", context_path=ctx, top_k=tk,
                                     opponents_path=cmd.get("opponents"),
                                     conditions_path=cmd.get("conditions"),
                                     field_pool_source=cmd.get("field_pool"))
        if any(k in cmd for k in ("top_k", "opponents", "conditions", "field_pool")):
            raise ValueError("top_k/opponents/conditions/field_pool on tune require frontier:true")
        return cmd_tune(f, "json", ctx)
    if op == "type-matchup":
        return cmd_type_matchup(cmd.get("attack_type"), cmd.get("pokemon"),
                                cmd.get("types"), cmd.get("ability"))
    if op == "rules-facts":
        return cmd_rules_facts()
    if op == "speed-ladder":
        return cmd_speed_ladder(cmd.get("species"), cmd.get("game_format") or cmd.get("format"),
                                cmd.get("set"), cmd.get("conditions"), cmd.get("limit"),
                                cmd.get("opponent_ranges", False), "json")
    if op == "counters":
        return cmd_counters(cmd.get("species"), cmd.get("game_format") or cmd.get("format"), cmd.get("top_n"), "json")
    if op == "ko-scan":
        return cmd_ko_scan(cmd.get("species"), cmd.get("game_format") or cmd.get("format"),
                           cmd.get("top_n"), cmd.get("direction", "both"), "json")
    if op == "scenario":
        return cmd_scenario(f)
    if op == "threshold":
        return cmd_threshold(f)
    if op == "select":
        return cmd_select(f, "json", ctx, with_check=bool(cmd.get("with_check")),
                          top_k=normalize_top_k(cmd.get("top_k")), opponents_path=cmd.get("opponents"),
                          conditions_path=cmd.get("conditions"),
                          filters=cmd.get("filters"),
                          require_no_c0=bool(cmd.get("require_no_c0")),
                          must_cover=_as_list(cmd.get("must_cover")),
                          require_member=_as_list(cmd.get("require_member")),
                          active_mega=cmd.get("active_mega"),
                          field_pool_source=cmd.get("field_pool"))
    if op == "matchup":
        return cmd_matchup(f, "json", ctx, normalize_top_k(cmd.get("top_k")),
                           view=cmd.get("view", "full"), as_checks=bool(cmd.get("as_checks")),
                           opponents_path=cmd.get("opponents"), conditions_path=cmd.get("conditions"),
                           with_selection=bool(cmd.get("with_selection")),
                           selection_filters=cmd.get("selection_filters"),
                           field_pool_source=cmd.get("field_pool"))
    if op == "field-buckets":
        lim = cmd.get("limit")
        return cmd_field_buckets(cmd.get("game_format") or cmd.get("format"),
                                 cmd.get("season"), int(lim) if lim is not None else 10, "json")
    if op == "fill":
        return cmd_fill(f, "json", ctx, cmd.get("slot"))
    if op == "replace":
        return cmd_replace(f, "json", ctx, with_check=bool(cmd.get("with_check")),
                           top_k=normalize_top_k(cmd.get("top_k")))
    if op == "repset":
        sp_arg = cmd.get("species")
        if isinstance(sp_arg, list):
            if not sp_arg or not all(isinstance(x, str) and x.strip() for x in sp_arg):
                raise ValueError("repset species list must be a non-empty list of species names")
            return cmd_repset_batch(sp_arg, cmd.get("game_format") or cmd.get("format"),
                                    cmd.get("season"), int(cmd.get("max_clusters", 3)))
        return cmd_repset(sp_arg, cmd.get("game_format") or cmd.get("format"),
                          cmd.get("season"), int(cmd.get("max_clusters", 3)), "json")
    if op == "oppmatrix":
        return cmd_oppmatrix(cmd.get("species"), cmd.get("game_format") or cmd.get("format"),
                             cmd.get("season"), cmd.get("vs"), "json",
                             as_checks=bool(cmd.get("as_checks")), all_species=cmd.get("all") is True)
    if op == "topmeta":
        return cmd_topmeta(cmd.get("game_format") or cmd.get("format"), cmd.get("scope"),
                           _as_list(cmd.get("species")))
    if op == "search":
        q = cmd.get("query")
        if isinstance(q, (dict, list)):
            q = json.dumps(q, ensure_ascii=False)
        return cmd_search(q, _as_list(cmd.get("species")), _as_list(cmd.get("has_move")),
                          _as_list(cmd.get("has_item")), _as_list(cmd.get("has_ability")),
                          cmd.get("game_format") or cmd.get("format"),
                          cmd.get("season"), cmd.get("limit"), bool(cmd.get("collapse", False)), "json",
                          where=cmd.get("where"))
    if op == "show":
        return cmd_show(cmd.get("team_id") or cmd.get("id"), cmd.get("game_format") or cmd.get("format"),
                        cmd.get("season"), "json")
    if op == "code":
        import team_codes
        try:
            emit_json(team_codes.lookup(str(f or ""), network=not bool(cmd.get("cache_only"))))
            return 0
        except team_codes.TeamCodeError as exc:
            emit_json(exc.result())
            return 0 if exc.code == "not_found" else 1
    if op == "bring-sheet":
        return cmd_bring_sheet(f, "json", candidate=cmd.get("candidate"), notes_arg=cmd.get("notes"), team_path=cmd.get("team"))
    if op == "image-ocr":
        imgs = cmd.get("images")
        if isinstance(imgs, list) and len(imgs) == 2:
            return cmd_image_ocr(imgs[0], imgs[1], cmd.get("game_format") or cmd.get("format"))
        return cmd_image_ocr(f, cmd.get("image2"), cmd.get("game_format") or cmd.get("format"))
    raise ValueError(f"unknown session op: {op!r}")


def cmd_session(spec_path: str | None, spec_json: str | None = None, fail_on_verdict: bool = False) -> int:
    """Run operators in one process with direct in-memory inputs and backward `$ref` resolution."""
    import io
    from contextlib import redirect_stdout
    try:
        if spec_json is not None:
            text = sys.stdin.read().lstrip("\ufeff") if spec_json == "-" else spec_json.lstrip("\ufeff")
        elif spec_path and spec_path.lstrip("\ufeff").lstrip().startswith(("[", "{")):
            text = spec_path.lstrip("\ufeff")
        elif spec_path:
            text = Path(spec_path).read_text(encoding="utf-8-sig")
        else:
            raise ValueError("session requires a spec.json file or --spec '<JSON array>' (use --spec - for stdin)")
        spec = json.loads(text)
    except (OSError, ValueError) as e:
        print(i18n.t('team_session_unreadable', e=e), file=sys.stderr)
        return 2
    if not isinstance(spec, list):
        print(i18n.t('team_session_not_list'), file=sys.stderr)
        return 2
    results: list[dict] = []
    full_results: list[dict] = []
    aggregate_out = output_path()
    # Track outputs written by earlier steps in this session so step i writing `--out foo.json`
    # and step j > i reading `file: foo.json` (e.g. `review` -> `bring-sheet`) is permitted while
    # pre-existing input files remain protected from accidental overwrite.
    planned_prior_outs: set[Path] = set()
    external_inputs: list[str] = []
    for cmd_item in spec:
        if not isinstance(cmd_item, dict):
            continue
        for field in FILE_FIELDS:
            v = cmd_item.get(field)
            if _is_disk_path(v) and Path(v).resolve() not in planned_prior_outs:
                external_inputs.append(v)
        step_out = cmd_item.get("out")
        if isinstance(step_out, str) and step_out and not Path(step_out).exists():
            planned_prior_outs.add(Path(step_out).resolve())
    if spec_json is None and spec_path and _is_disk_path(spec_path):
        external_inputs.append(spec_path)
    try:
        protect_inputs(aggregate_out, external_inputs)
    except ValueError as exc:
        raise OutputError(str(exc)) from exc
    destinations = {Path(aggregate_out).resolve()} if aggregate_out else set()
    produced_outs: set[Path] = set()
    with worker.session():
        for cmd in spec:
            if not isinstance(cmd, dict):
                error = {"op": None, "error": i18n.Msg('team_session_cmd_not_object', type=type(cmd).__name__)}
                results.append(error)
                full_results.append(error)
                continue
            op = cmd.get("op")
            buf = io.StringIO()
            try:
                resolved = _resolve_session_refs(cmd, full_results)
                out = resolved.pop("out", None)
                if out is not None and (not isinstance(out, str) or not out):
                    raise ValueError("session out must be a nonempty file path")
                if out:
                    destination = Path(out).resolve()
                    if destination in destinations:
                        raise ValueError("session output paths must be distinct, including the aggregate --out")
                    destinations.add(destination)
                step_inputs = [
                    resolved[f] for f in FILE_FIELDS
                    if _is_disk_path(resolved.get(f)) and Path(resolved[f]).resolve() not in produced_outs
                ]
                protect_inputs(out, external_inputs + step_inputs)
                raw_op = str(op).strip()
                if raw_op in _SESSION_GROUP_OP_ALIAS:
                    resolved = {**resolved, "op": _SESSION_GROUP_OP_ALIAS[raw_op]}
                    command = _SESSION_GROUP_OP_ALIAS[raw_op]
                else:
                    command = raw_op.replace("_", "-")
                if command == "team-code":
                    command = "code"
                # Allow `view: "brief"` gracefully on any operator (passing through unchanged on
                # already-small ops like `repset` / `speed-ladder` / `fill`), while keeping
                # `view: "summary"` strictly gated to `VIEW_COMMANDS`.
                raw_view = resolved.get("view")
                if raw_view == "brief" and command not in VIEW_COMMANDS:
                    resolved.pop("view", None)
                    view = None
                else:
                    view = resolved.pop("view", None) if command in team_views.COMMANDS else resolved.get("view")
                limit = resolved.pop("summary_limit", 6)
                if view is not None and (command not in VIEW_COMMANDS or view not in {"full", "summary", "brief"}):
                    raise ValueError("view must be full|summary|brief on a supported operator; see schema")
                if type(limit) is not int or limit < 1:
                    raise ValueError("summary_limit must be a positive integer")
                if "summary_limit" in cmd and (command not in team_views.LIMITED_COMMANDS or view not in {"summary", "brief"}):
                    raise ValueError("summary_limit requires view:summary on a supported operator")
                with output_options(out, command=command, view=view, limit=limit) as state, redirect_stdout(buf):
                    rc = _dispatch_session_op(resolved)
                if out:
                    produced_outs.add(Path(out).resolve())
                payload = buf.getvalue().strip()
                displayed = json.loads(payload) if payload else None
                results.append({"op": op, "rc": rc, "result": displayed})
                full_results.append({"op": op, "rc": rc,
                                     "result": state.full if state.emitted else displayed})
            except Exception as e:  # noqa: BLE001
                error = {"op": op, "error": str(e)}
                results.append(error)
                full_results.append(error)
    emit_json(full_results, projector=lambda value, view: results)
    failed = any(item.get("error") or item.get("rc", 1) != 0 or _result_failed(item.get("result"))
                 for item in full_results)
    return 1 if fail_on_verdict and failed else 0


def _canonicalize_repset_species(species: str, fmt: str) -> tuple[str, str | None, list[str]]:
    """Resolve a requested battle form without broadening it to a storage convention."""
    warns = []
    try:
        rec = resolve_names([species], "pokemon", fuzzy=True).get(species, {})
    except DexUnavailable:
        warns.append(i18n.Msg('team_dex_down_query_library'))
        return species, None, warns
    if not (rec.get("ok") and rec.get("canonical")):
        warns.append(i18n.Msg('team_dex_unresolved_library', species=repr(species)))
        return species, None, warns
    if rec.get("match_type") == "fuzzy":
        warns.append(i18n.Msg('team_name_corrected', frm=species, to=rec["canonical"],
                             distance=rec.get("distance"), score=rec.get("score")))
    return rec["canonical"], None, warns


def _format_repset_md(species: str, fmt: str, archetypes: list[dict], resolved: str | None = None,
                      item_filter: str | None = None) -> str:
    """Human-readable archetype report. Objective FACTS only — coverage/share/sample are provenance,
    NEVER a strength score, and archetypes are listed by real-team prevalence, not 'best'."""
    title = species
    if resolved and resolved != species:
        flt = f" @ {item_filter}" if item_filter else ""
        title = f"{species} → {resolved}{flt}"
    if not archetypes:
        return i18n.t('team_repset_none', title=title, fmt=fmt)
    lines = [f"### {title} — {i18n.t('team_repset_archetypes_title', fmt=fmt)}",
             "_" + i18n.t('team_repset_subtitle') + "_\n"]
    if item_filter:
        # The pool is the item-filtered subpool (doubles-Mega isolation), NOT the whole base species.
        # Spell that out so `covers ... of teams` below is read against the filtered pool, never as
        # base-species coverage (audit 2026-06-26).
        total = archetypes[0].get("species_sample_total")
        pool = archetypes[0].get("species_sample")
        if total is not None and pool is not None:
            lines.append("_" + i18n.t('team_repset_pool_filtered', item_filter=item_filter,
                                       pool=pool, total=total, resolved=resolved) + "_\n")
    for i, a in enumerate(archetypes, 1):
        cl = a.get("cluster")
        if cl:
            head = f"**#{i}** item=`{cl['item']}` / ability=`{cl['ability']}`"
            cov = a.get("coverage")
            # coverage is denominated on the (item-filtered) species pool, so name THAT pool size
            # (`species_sample`), not the cluster size (`sample`) — else "covers 0.6 of the 3 teams" when
            # the pool is 5 (audit 2026-06-26: matches the 9856e9d denominator-honesty fix).
            pool_n = a.get("species_sample", a["sample"])
            pool_word = (i18n.t('team_repset_pool_word_filtered', pool_n=pool_n, item_filter=item_filter)
                         if item_filter else i18n.t('team_repset_pool_word'))
            cov_s = f", {i18n.t('team_repset_covers', cov=cov)}{pool_word}" if cov is not None else ""
        else:
            # Fragmented fallback: no dominant (item,ability) archetype. Do NOT claim a cluster
            # coverage — the global modal is on share=count/sample of the pool, not 100% (audit).
            head = f"**#{i}** {i18n.t('team_repset_fragmented', sample=a['sample'])}"
            cov_s = ""
        lines.append(f"{head} — {a['nature']} · {i18n.t('team_repset_modal_set')} {a['count']}/{a['sample']} "
                     f"({i18n.t('team_repset_share')} {a['share']}{cov_s}) · "
                     f"{i18n.t('confidence')} **{a['confidence']}**")
        lines.append(f"  - {i18n.t('team_repset_moves')}: {', '.join(a['moves']) or '—'}")
        if note := query_identity.registration_note(a):
            lines.append(f"  - {note}")
        sps = a.get("sps")
        if sps:
            # The spread's OWN sample stats: only some modal-set teams carry a spread, so its
            # count/sample/confidence differ from the set's (a 4/29 spread must not read as the set's
            # high — audit 2026-07-02). Confidence sits on the investment SHAPE (the direction real
            # players converge on); the line shown is the modal real line within it, and a second
            # shape big enough to matter is disclosed (bimodality).
            sc, ss, scf = a.get("spread_count"), a.get("spread_sample"), a.get("spread_confidence")
            shape, shc = a.get("spread_shape"), a.get("spread_shape_count")
            if shape is not None and shc:
                basis = f"; shape {repset.shape_label(shape)} {shc}/{ss}, {scf}; line {sc}/{shc}"
            elif sc:
                basis = f"; spread {sc}/{ss}, {scf}"
            else:
                basis = ""
            ru = a.get("spread_shape_runner_up")
            if ru:
                basis += f"; 2nd shape {repset.shape_label(ru['shape'])} {ru['count']}/{ss}"
            origin = a.get("spread_origin") or "real-team"
            lines.append(f"  - {i18n.t('team_repset_sp_real', sps=sps)}  _[spread_origin={origin}{basis}]_")
        else:
            lines.append(f"  - {i18n.t('team_repset_sp_none')}")
    return "\n".join(lines)


def cmd_repset(species: str, fmt: str | None, season: str | None, max_clusters: int,
               out_fmt: str) -> int:
    """Query the real-team library for a species' up-to-N (item,ability) archetypes.

    Facts only: every set carries cluster/coverage/share/sample/spread_origin/confidence and is NEVER a
    strength score. Format is REQUIRED (no single/double default — never mix metagames); omitted season
    reads the current rule pool (an empty library yields an empty result, not an error). The raw species is
    canonicalized via dex first, then matched against the actual battle-form library view."""
    if not fmt:
        print(i18n.t('team_repset_needs_format'), file=sys.stderr)
        return 2
    if max_clusters < 1:
        print(i18n.t('team_repset_max_clusters'), file=sys.stderr)
        return 2
    scope = _library_scope(fmt, season, None)
    try:
        resolved, item_filter, name_warns = _canonicalize_repset_species(species, fmt)
        teams = _scope_teams(fmt, scope)
        teams, identities = _cached_battle_view(fmt, teams, [{"species": resolved}])
        archetypes = repset.representative_sets_from_teams(
            resolved, fmt, teams, max_clusters=max_clusters, item=item_filter)
        archetypes = canonical_spreads(archetypes)
    except Exception as e:
        print(i18n.t('team_repset_failed', e=e), file=sys.stderr)
        return 2
    # repset reads real-team data (exact partition for --season, same-rule pool by default), so stamp the
    # actual data season/rule provenance instead of mislabeling it as the current base.
    stamp, env_warn = _scope_stamp(scope, teams, None)
    warns = list(name_warns) + list(env_warn)
    if scope.get("kind") == "rule":
        partition_count = repset.partition_count_for_rule(fmt, scope["rule"])
        partition_empty = (partition_count == 0) if partition_count is not None else (not teams)
    else:
        partition_count = repset.partition_count(fmt, scope.get("season"))
        partition_empty = (partition_count == 0) if partition_count is not None else (not teams)
    if not archetypes and partition_empty:
        # empty result + empty partition = a season typo, not "this species has no real-team data";
        # mirror observed's guard (zero rows != no evidence) so the AI doesn't wrongly fall back to meta
        # when it actually queried a non-existent season (audit 2026-07-06).
        warns.append(i18n.Msg('team_observed_empty_partition',
                              season=scope.get("season") or scope.get("rule"), fmt=fmt))
    payload = {
        "query": {"species": species, "resolved": resolved, "item_filter": item_filter,
                  "format": fmt, **_scope_query(scope, teams), "max_clusters": max_clusters},
        "archetypes": archetypes,
        "identity_basis": "dex_battle_form", "identity_gaps": identities.gaps,
        "environment": stamp,
        "note": "real-team (item,ability)-clustered archetypes by prevalence; facts only, no strength "
                "score; empty when the library is too thin (resolve via meta fallback).",
    }
    if warns:
        payload["warnings"] = warns
    if out_fmt == "json":
        emit_json(payload)
    else:
        print(_env_header(stamp, warns) + "\n")
        print(_format_repset_md(species, fmt, archetypes, resolved, item_filter))
    return 0


def cmd_repset_batch(species_list: list[str], fmt: str | None, season: str | None,
                     max_clusters: int) -> int:
    """Batch `repset` across multiple species in one `session` step sharing one library projection."""
    if not fmt:
        print(i18n.t('team_repset_needs_format'), file=sys.stderr)
        return 2
    if max_clusters < 1:
        print(i18n.t('team_repset_max_clusters'), file=sys.stderr)
        return 2
    scope = _library_scope(fmt, season, None)
    raw_teams = _scope_teams(fmt, scope)
    stamp, env_warn = _scope_stamp(scope, raw_teams, None)
    projected_teams, base_identities = _cached_battle_view(fmt, raw_teams)
    results_map: dict[str, dict[str, Any]] = {}
    all_warns: list[Any] = list(env_warn)
    for sp in species_list:
        resolved, item_filter, name_warns = _canonicalize_repset_species(sp, fmt)
        all_warns.extend(name_warns)
        archetypes = repset.representative_sets_from_teams(
            resolved, fmt, projected_teams, max_clusters=max_clusters, item=item_filter,
        )
        results_map[sp] = {
            "resolved": resolved,
            "archetypes": canonical_spreads(archetypes),
        }
    out_doc: dict[str, Any] = {
        "kind": "repset_batch",
        "format": fmt,
        **_scope_query(scope, raw_teams),
        "max_clusters": max_clusters,
        "results": results_map,
        "identity_basis": "dex_battle_form",
        "identity_gaps": base_identities.gaps,
        "environment": stamp,
    }
    if all_warns:
        out_doc["warnings"] = all_warns
    emit_json(out_doc)
    return 0


def cmd_counters(species, game_format, top_n, fmt):
    return _cmd_cached_facts("counters", counters, species, game_format, top_n, fmt)


def cmd_ko_scan(species, game_format, top_n, direction, fmt):
    return _cmd_cached_facts("ko-scan", ko_scan, species, game_format, top_n, fmt, direction=direction)


def cmd_scenario(path):
    try:
        spec = path if isinstance(path, dict) else json.loads(
            path.lstrip("\ufeff") if (isinstance(path, str) and path.lstrip("\ufeff").lstrip().startswith("{") and not Path(path).exists())
            else Path(path).read_text(encoding="utf-8-sig")
        )
        if not isinstance(spec, dict):
            raise counters.QueryError("scenario input must be a JSON object", query="scenario")
        fmt = spec.get("format")
        if fmt not in ("single", "double"):
            raise counters.QueryError("format must be single or double", code="unknown_format", query="format")
        cache = oppcache.load_cache(fmt, environment.CURRENT_RULE)
        if cache is None:
            raise counters.QueryError("no current opponent cache for this format", code="not_found", query="scenario")
        if (cache.get("built_for") or {}).get("rule") != environment.CURRENT_RULE:
            raise oppcache.StaleCacheError("opponent cache does not match the current rule")
        out = scenario.query(spec, cache)
        out["environment"], warns = environment.resolve(data_rule=(cache.get("built_for") or {}).get("data_rule"),
                                                         data_seasons=(cache.get("built_for") or {}).get("data_seasons"))
        if warns:
            out["warnings"] = warns
        emit_json(out)
        return 0
    except counters.QueryError as exc:
        emit_json(exc.result())
        return 0 if exc.code == "not_found" else 1
    except oppcache.StaleCacheError as exc:
        emit_json({"ok": False, "query": "scenario", "error": {"code": "authority_mismatch", "message": str(exc)}})
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        emit_json({"ok": False, "query": "scenario", "error": {"code": "bad_input", "message": str(exc)}})
    except (DexUnavailable, NcpUnavailable, NcpInputError) as exc:
        emit_json({"ok": False, "query": "scenario", "error": {"code": "engine_unavailable", "message": str(exc)}})
    return 1


def cmd_threshold(path):
    try:
        spec = path if isinstance(path, dict) else json.loads(
            path.lstrip("\ufeff") if (isinstance(path, str) and path.lstrip("\ufeff").lstrip().startswith("{") and not Path(path).exists())
            else Path(path).read_text(encoding="utf-8-sig")
        )
        if not isinstance(spec, dict):
            raise counters.QueryError("threshold input must be a JSON object", query="threshold")
        fmt = spec.get("format")
        if fmt not in ("single", "double"):
            raise counters.QueryError("format must be single or double", code="unknown_format", query="format")
        cache = oppcache.load_cache(fmt, environment.CURRENT_RULE)
        if cache is None:
            raise counters.QueryError("no current opponent cache for this format", code="not_found", query="threshold")
        if (cache.get("built_for") or {}).get("rule") != environment.CURRENT_RULE:
            raise oppcache.StaleCacheError("opponent cache does not match the current rule")
        out = threshold.query(spec, cache)
        built = cache.get("built_for") or {}
        out["environment"], warns = environment.resolve(data_rule=built.get("data_rule"),
                                                         data_seasons=built.get("data_seasons"))
        if warns:
            out["warnings"] = warns
        emit_json(out)
        return 0
    except counters.QueryError as exc:
        emit_json(exc.result())
        return 0 if exc.code == "not_found" else 1
    except oppcache.StaleCacheError as exc:
        emit_json({"ok": False, "query": "threshold", "error": {"code": "authority_mismatch", "message": str(exc)}})
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        emit_json({"ok": False, "query": "threshold", "error": {"code": "bad_input", "message": str(exc)}})
    except (DexUnavailable, NcpUnavailable, NcpInputError) as exc:
        emit_json({"ok": False, "query": "threshold", "error": {"code": "engine_unavailable", "message": str(exc)}})
    return 1


def _cmd_cached_facts(command, operator, species, game_format, top_n, fmt, **options):
    try:
        if command == "ko-scan" and options.get("direction") not in ko_scan.DIRECTIONS:
            raise counters.QueryError("direction must be both, attacking or defending", query="direction")
        canonical, top_n, flags = counters.prepare(species, game_format, top_n, resolve_names)
        cache = oppcache.load_cache(game_format, environment.CURRENT_RULE)
        if cache is None:
            raise counters.QueryError("no opponent cache for the current rule and format", code="not_found", query=command)
        if (cache.get("built_for") or {}).get("rule") != environment.CURRENT_RULE:
            raise oppcache.StaleCacheError("opponent cache does not match the current rule")
        out = operator.query(cache, canonical, game_format, top_n, **options)
    except counters.QueryError as exc:
        emit_json(exc.result())
        return 0 if exc.code == "not_found" else 1
    except oppcache.StaleCacheError as exc:
        emit_json({"ok": False, "query": command, "error": {"code": "authority_mismatch", "message": str(exc)}})
        return 1
    except (DexUnavailable, OSError, ValueError, KeyError, TypeError) as exc:
        emit_json({"ok": False, "query": command, "error": {"code": "engine_unavailable", "message": str(exc)}})
        return 1
    built = cache.get("built_for") or {}
    out["environment"], warns = environment.resolve(data_rule=built.get("data_rule"), data_seasons=built.get("data_seasons"))
    out["name_resolution"] = flags
    if warns:
        out["warnings"] = warns
    _emit_name_flags(flags)
    if fmt == "json":
        emit_json(canonical_spreads(out))
    else:
        print(operator.format_md(out))
    return 0


def cmd_oppmatrix(species: str | None, fmt: str | None, season: str | None,
                  vs: str | None, out_fmt: str, as_checks: bool = False, all_species: bool = False) -> int:
    """Read the precomputed opponent observed-build matchup cache (M5 step 2). FACTS ONLY —
    a retained-build reference grid, every cell `low` confidence (reason=vs-observed-build); it is
    NOT your team (match a real team LIVE via `matchup`). Format is REQUIRED (metagames never mixed);
    season defaults to the current base. Explicit `--all` prints the whole matrix; `species` restricts
    that attacker's row; with `--vs` only the one ordered (attacker -> defender) cell. The cache is
    built by the dev pipeline (`update.py team-cache`); a missing file is reported, not an error."""
    if not fmt:
        print(i18n.t('team_oppmatrix_needs_format'), file=sys.stderr)
        return 2
    if (not species and not all_species) or (vs and not species) or (all_species and (species or vs)):
        print("oppmatrix requires an attacker: team.py oppmatrix Garchomp --game-format double "
              "[--vs Charizard]. Use --all explicitly for the full matrix (tens of MB); "
              "do not combine --all with an attacker or --vs.", file=sys.stderr)
        return 2
    season = season or environment.CURRENT_SEASON
    # The cache is keyed by RULE. `--season` stays accepted (it is how users think about the
    # environment) but resolves to its regulation first: seasons sharing a rule share one matrix,
    # so `--season M-3` and `--season M-4` under M-B correctly read the same file.
    rule = environment.rule_for_season(season) or environment.CURRENT_RULE
    cache = oppcache.load_cache(fmt, rule)
    built_for = (cache or {}).get("built_for") or {}
    stamp, env_warn = environment.resolve(
        season, None,
        data_rule=built_for.get("data_rule"),
        data_seasons=built_for.get("data_seasons"),
    )
    if cache is None:
        msg = i18n.Msg('team_oppmatrix_no_cache', rule=rule, fmt=fmt)
        if out_fmt == "json":
            emit_json(canonical_spreads({"ok": False, "query": {"format": fmt, "season": season,
                                                                  "rule": rule},
                              "environment": stamp,
                              "error": {"code": "no_cache", "message": msg}}))
        else:
            print(_env_header(stamp, env_warn) + "\n\n" + msg)
        return 0
    # Canonicalize aliases / Mega display names. The check view intentionally keeps a species query
    # as a species so it expands to every retained build; the raw KO view still resolves a plain name
    # to its representative row for its compact historical CLI behavior.
    warns: list[str] = list(env_warn)
    canonical_atk = _canonicalize_oppmatrix_name(species, warns) if species else None
    canonical_dfd = _canonicalize_oppmatrix_name(vs, warns) if vs else None
    atk = canonical_atk if as_checks else (_resolve_cache_key(cache, canonical_atk)
                                           if canonical_atk else None)
    dfd = canonical_dfd if as_checks else (_resolve_cache_key(cache, canonical_dfd)
                                           if canonical_dfd else None)
    if not as_checks and ((canonical_atk and atk is None) or (canonical_dfd and dfd is None)):
        missing = canonical_atk if atk is None else canonical_dfd
        if out_fmt == "json":
            emit_json({"ok": False, "query": "oppmatrix", "environment": stamp,
                       **({"warnings": warns} if warns else {}),
                       "error": {"code": "not_found", "message": f"no retained build for the exact battle form {missing}"}})
        else:
            print(f"no retained build for the exact battle form {missing}")
        return 0
    if dfd and not atk:
        print(i18n.t('team_oppmatrix_vs_needs_attacker'), file=sys.stderr)
        return 2
    if as_checks:
        # Derived check-grade view over the retained observed-build grid (design §17). A REFERENCE grid,
        # not your team; `species` restricts the row and `--vs` restricts its opponent.
        derived = oppcache.derive_checks(cache, atk, dfd)
        if out_fmt == "json":
            query = {"species": species, "resolved_attacker": atk,
                     "vs": vs, "resolved_defender": dfd, "format": fmt,
                     "season": season, "as_checks": True}
            payload = {"query": query,
                       "built_for": cache.get("built_for"), "environment": stamp, **derived}
            if warns:
                payload["warnings"] = warns
            emit_json(canonical_spreads(payload))
        else:
            print(_env_header(stamp, warns) + "\n")
            blocks = []
            for attacker_key, coverage in (derived.get("summaries") or {}).items():
                blocks.append(f"## {attacker_key}\n\n" + format_check_coverage_md(
                    {**derived, "check_coverage": coverage}))
            print("\n\n".join(blocks) if blocks else format_check_coverage_md(
                {**derived, "check_coverage": None}))
        return 0
    if out_fmt == "json":
        if atk and dfd:
            payload: dict = {"attacker": atk, "defender": dfd, "cell": oppcache.cell(cache, atk, dfd)}
        elif atk:
            payload = {"attacker": atk, "row": oppcache.attacker_row(cache, atk)}
        else:
            payload = cache
        payload = {"query": {"species": species, "resolved_attacker": atk, "resolved_defender": dfd,
                             "format": fmt, "season": season},
                   "built_for": cache.get("built_for"), "confidence": cache.get("confidence"),
                   "confidence_reason": cache.get("confidence_reason"), "environment": stamp, **payload}
        if warns:
            payload["warnings"] = warns
        emit_json(canonical_spreads(payload))
    else:
        print(_env_header(stamp, warns) + "\n")
        print(oppcache.format_oppcache_md(canonical_spreads(cache), attacker=atk, defender=dfd))
    return 0


def _canonicalize_oppmatrix_name(name: str, warns: list[str]) -> str:
    """Resolve a raw alias / Mega display name to the cache's key (the meta canonical English name).
    On a dex miss, keep the raw name (the lookup just won't match — reported, not fatal)."""
    if name.startswith("variant:"):
        return name
    try:
        info = lookup_pokemon([name], fuzzy=True).get(name, {})
    except DexUnavailable:
        warns.append(i18n.Msg('team_dex_down_query_cache'))
        return name
    if info.get("found"):
        if info.get("resolution"):
            rec = info["resolution"]
            warns.append(i18n.Msg('team_name_corrected', frm=name, to=info.get("name"),
                                 distance=rec.get("distance"), score=rec.get("score")))
        return info.get("name") or name
    warns.append(i18n.Msg('team_dex_unresolved_cache', name=repr(name)))
    return name


def _resolve_cache_key(cache: dict, canonical: str) -> str:
    """Map a dex-canonical name to the matrix key it actually lives under.

    The variant-expanded matrix is keyed by `variant_id` (`<species>#<item>|<ability>`), so a plain
    species query resolves to that species' MODAL build — the one a reader means by default. Passing
    a `variant_id` verbatim still wins outright, which is how you ask for a specific build.

    A Mega is ranked by meta under its BASE name (e.g. 'Staraptor') while the row's ``run_form`` is
    the Mega ('Mega Staraptor'), so a 'Mega Staraptor' query — itself a valid dex canonical — must
    reverse-resolve to the build that actually runs as it."""
    if canonical is None:
        return canonical
    sets = cache.get("sets") or {}
    keys = oppcache.selector_keys(cache, canonical, list(sets))

    def prevalence(key):
        config = sets[key] or {}
        def number(field):
            value = config.get(field)
            return value if isinstance(value, (int, float)) else -1
        return bool(config.get("is_modal")), number("coverage"), number("variant_count")

    return max(keys, key=prevalence, default=None)


def _build_search_query(query_arg: str | None, species: list[str] | None, has_move: list[str] | None,
                        has_item: list[str] | None, has_ability: list[str] | None,
                        fmt: str | None, season: str | None, limit: int | None, collapse: bool) -> dict:
    """Assemble the search query. `--query <json>` is the authoritative, fully-general form (per-member
    conjunctions); the convenience flags build one slot per value for the common cases."""
    if query_arg:
        parsed = json.loads(query_arg)   # JSONDecodeError (a ValueError) on malformed json → bad_input
        if isinstance(parsed, list):
            q = {"members": parsed}
        elif isinstance(parsed, dict):
            q = dict(parsed)
        else:
            raise ValueError(f"--query must be a JSON object {{members:[...]}} or a list of slots, "
                             f"got {type(parsed).__name__}")
    else:
        members = [{"species": s} for s in (species or [])]
        members += [{"move": m} for m in (has_move or [])]
        members += [{"item": it} for it in (has_item or [])]
        members += [{"ability": ab} for ab in (has_ability or [])]
        q = {"members": members}
    if fmt:
        q["game_format"] = fmt
    if season:
        q["season"] = season
    if limit is not None:
        q["limit"] = limit
    if collapse:
        q["collapse"] = True
    return q


def _format_member_line(m: dict) -> str:
    bits = [b for b in [m.get("item"), m.get("ability"), m.get("nature")] if b]
    head = f"  - {m.get('species')}" + (f" @ {' · '.join(bits)}" if bits else "")
    moves = ", ".join(m.get("moves") or []) or "—"
    sp = f"  [{'/'.join(f'{k}{v}' for k, v in (m.get('spread') or {}).items())}]" if m.get("spread") else ""
    return f"{head}{sp}\n      {moves}"


def _format_search_md(out: dict) -> str:
    lines = [f"### {i18n.t('team_search_title', fmt=out['game_format'])}",
             i18n.t('team_search_summary', match=out['match_count'], scanned=out['scanned'])]
    if out.get("unresolved_conditions"):
        u = ", ".join(f"{c['kind']}:{c['value']}" for c in out["unresolved_conditions"])
        lines.append(i18n.t('team_search_unresolved', u=u))
    if out.get("collapsed"):
        for g in out.get("groups", []):
            lines.append(f"\n**{' + '.join(g['species_set'])}** — {i18n.t('team_search_variants', n=g['variant_count'])}")
            for v in g["variants"]:
                lines.append(f"  · `{v['id']}`")
    else:
        for t in out.get("teams", []):
            perf = t.get("performance") or {}
            tag = f" ({perf.get('kind')}#{perf.get('placing')})" if perf.get("placing") else ""
            lines.append(f"\n`{t['id']}`{tag}")
            for m in t["pokemon"]:
                lines.append(_format_member_line(m))
    return "\n".join(lines)


# The sample library is AI-facing RAW observed teams. Per the library guardrail (design §17: the library
# participates only via aggregation / co-occurrence, and whole real teams are NOT echoed to end users),
# search/show tag their output so an AI treats it as retrieval-to-summarize, not a user-facing card. The
# user-facing aggregate is `repset` (archetype clusters). This is a signal, not an enforcement — the skill
# is the facts layer; honoring the guardrail is the AI bridge's job.
_OBSERVED_TEAM_DISCLOSURE = {
    "class": "observed_real_team",
    "audience": "ai_facing",
    "note": "Raw observed tournament team(s), facts only. Summarize / aggregate before presenting to an "
            "end user — do NOT echo whole real teams verbatim (library guardrail). For a user-facing "
            "aggregate use `repset` (archetype clusters).",
}


def cmd_search(query_arg, species, has_move, has_item, has_ability, fmt, season, limit, collapse,
               out_fmt: str, where=None) -> int:
    """Search the real-team library by any combination of per-member conditions (facts only).
    `where` (a boolean AND/OR/NOT JSON query, or '-' for stdin) takes precedence over the slot/flag form."""
    # Default to the CURRENT RULE pool across its season partitions. `--season M-x` remains an exact
    # partition query and `--season all` is the explicit all-regulations scan.
    cross_season = (season == "all")
    resolved_season = None if cross_season else season
    resolved_rule = None if (cross_season or resolved_season) else environment.CURRENT_RULE
    try:
        if where is not None:
            ast = json.loads(sys.stdin.read().lstrip("\ufeff")) if where == "-" else json.loads(where.lstrip("\ufeff"))
            out = libsearch.search_where(ast, game_format=fmt, season=resolved_season, rule=resolved_rule,
                                         limit=limit, collapse=collapse)
        else:
            q = _build_search_query(query_arg, species, has_move, has_item, has_ability, fmt, resolved_season, limit, collapse)
            out = libsearch.search(q, season=resolved_season, rule=resolved_rule, collapse=collapse)
    except ValueError as e:
        # Malformed --query JSON (json.JSONDecodeError is a ValueError) or a bad query shape/format is a
        # genuine bad REQUEST (§3): emit the uniform error on stdout, exit 1 — so an AI caller parsing the
        # JSON gets a `bad_input` code, not an unparseable traceback (matches cmd_show's error discipline).
        if out_fmt == "json":
            emit_json({
                "ok": False, "query": where if where is not None else (query_arg or "(flags)"),
                "error": {"code": "bad_input", "message": str(e)}})
        else:
            print(i18n.t('team_search_bad_input', e=e))
        return 1
    except DexUnavailable as e:
        print(i18n.t('team_dex_unavailable', e=e), file=sys.stderr)
        return 2
    if cross_season:
        out["environment"] = {"cross_season": True,
                              "note": "all seasons incl. old regulations; each team's own `season` labels it"}
        env_warn: list = []
        stamp = None
    else:
        if resolved_rule:
            stamp, env_warn = environment.resolve(data_rule=resolved_rule,
                                                  data_seasons=out.get("data_seasons") or [])
        else:
            stamp, env_warn = environment.resolve(data_season=resolved_season,
                                                  data_rule=environment.rule_for_season(resolved_season))
        out["environment"] = stamp
        if env_warn:
            out["warnings"] = (out.get("warnings") or []) + list(env_warn)
        if out.get("scanned") == 0:
            # nothing scanned = the season partition is empty (usually a season typo), NOT "no team
            # matches your query"; mirror observed/repset so a mistyped --season is not read as evidence
            # of absence (zero rows != no evidence — audit 2026-07-06).
            out["warnings"] = (out.get("warnings") or []) + [
                i18n.Msg('team_observed_empty_partition',
                         season=resolved_season or resolved_rule, fmt=(fmt or "all"))]
    out["disclosure"] = _OBSERVED_TEAM_DISCLOSURE
    if out_fmt == "json":
        emit_json(out)
    else:
        header = (i18n.t('team_search_cross_season') if cross_season else _env_header(stamp, env_warn))
        print(header + "\n")
        print(_format_search_md(out))
        print("\n_" + i18n.t('team_observed_disclosure') + "_")
    return 0


def cmd_show(team_id: str, fmt: str | None, season: str | None, out_fmt: str) -> int:
    """Fetch one team's full config by the content id returned from `search`."""
    team = libsearch.get_team(team_id, game_format=fmt, season=season)
    if team is None:
        # A graceful lookup-miss (§3): uniform error shape on stdout for json, localized prose for md,
        # exit 0 — matching `oppmatrix`'s no-cache path, not a hard failure.
        if out_fmt == "json":
            emit_json({
                "ok": False, "query": team_id,
                "error": {"code": "not_found", "message": f"no team with id {team_id}"}})
        else:
            print(i18n.t('team_show_not_found', id=team_id))
        return 0
    team["disclosure"] = _OBSERVED_TEAM_DISCLOSURE
    if out_fmt == "json":
        emit_json(team)
    else:
        perf = team.get("performance") or {}
        tag = f" ({perf.get('kind')} #{perf.get('placing')})" if perf.get("placing") else ""
        print(f"### `{team['id']}` · {team['season']} {team['format']}{tag}")
        for m in team["pokemon"]:
            print(_format_member_line(m))
        print("\n_" + i18n.t('team_observed_disclosure') + "_")
    return 0


def cmd_field_buckets(game_format: str | None, season: str | None, max_teams: int, out_fmt: str) -> int:
    """Emit sanitized frequency-weighted built-in field buckets from the observed real-team library."""
    if game_format not in ("single", "double"):
        emit_json({"ok": False, "query": "field-buckets",
                   "error": {"code": "bad_input", "message": "field-buckets requires --game-format single|double"}})
        return 2
    if max_teams < 1 or max_teams > field_pool.BUCKET_MAX_TEAMS:
        emit_json({"ok": False, "query": "field-buckets",
                   "error": {"code": "bad_input",
                             "message": f"limit must be in 1..{field_pool.BUCKET_MAX_TEAMS}"}})
        return 2
    scope = _library_scope(game_format, season, None)
    scoped_teams = _scope_teams(game_format, scope)
    stamp, env_warn = _scope_stamp(scope, scoped_teams, None)
    rule_scope = scope.get("rule") or stamp.get("rule")
    exact_season = scope.get("season") if scope.get("kind") == "season" else None
    bucket = field_pool.build_builtin_bucket(
        game_format,
        rule=rule_scope,
        season=exact_season,
        teams_override=scoped_teams,
        max_teams=max_teams,
    )
    payload = {
        "kind": "field_buckets",
        "format": game_format,
        "environment": stamp,
        "buckets": [bucket],
        **({"warnings": env_warn} if env_warn else {}),
    }
    if out_fmt == "json":
        emit_json(canonical_spreads(payload))
    else:
        print(_env_header(stamp, env_warn) + "\n")
        print(f"# {bucket['name']} ({len(bucket['teams'])} teams, scanned {bucket['total_teams_scanned']})\n")
        for idx, tm in enumerate(bucket["teams"], 1):
            print(f"- **{idx}. {tm['label']}** (x{int(tm['weight'])}) — {', '.join(m['species'] for m in tm['pokemon'])}")
    return 0


def cmd_bring_sheet(path: Any, out_fmt: str, candidate: int | None = None,
                    notes_arg: str | None = None, team_path: Any = None) -> int:
    """Render a deterministic pre-match Bring Sheet (P3b) with 5-tuple watermark from any team artifact."""
    import bring_sheet
    raw, errs = _raw_json(path, json_only=True)
    if raw is None or not isinstance(raw, dict):
        if out_fmt == "json":
            emit_json({"ok": False, "query": "bring-sheet",
                       "error": {"code": "bad_input", "message": "bring-sheet expects a JSON artifact or team-json"}})
        else:
            _emit_contract_errs(errs, out_fmt)
        return 2
    team_override = None
    if team_path is not None:
        team_raw, team_errs = _raw_json(team_path, json_only=True)
        if (
            team_raw is None
            or not isinstance(team_raw, dict)
            or not isinstance(team_raw.get("pokemon"), list)
            or not team_raw["pokemon"]
        ):
            if out_fmt == "json":
                emit_json({"ok": False, "query": "bring-sheet",
                           "error": {"code": "bad_input",
                                     "message": "bring-sheet --team expects a team-json object with a non-empty pokemon list"}})
            else:
                if team_errs:
                    _emit_contract_errs(team_errs, out_fmt)
                else:
                    print("error: bring-sheet --team expects a team-json object with a non-empty pokemon list", file=sys.stderr)
            return 2
        team_override = team_raw
    user_notes = None
    if notes_arg:
        p = Path(notes_arg)
        user_notes = p.read_text(encoding="utf-8") if p.is_file() else notes_arg
    lang = i18n.lang()
    try:
        res = bring_sheet.build_bring_sheet(
            raw, candidate_index=candidate, user_notes=user_notes, team_override=team_override, lang=lang
        )
    except ValueError as exc:
        if out_fmt == "json":
            emit_json({"ok": False, "query": "bring-sheet",
                       "error": {"code": "bad_input", "message": str(exc)}})
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 2
    if out_fmt == "json":
        emit_json(res)
    else:
        print(res["markdown"], end="")
    return 0


def cmd_image_ocr(img1: str | None, img2: str | None, game_format: str | None = None) -> int:
    """Solve a 6-member Champions team from a pair of official summary screenshots (Ability + Stats)."""
    import team_image_ocr
    if game_format not in (None, "single", "double"):
        emit_json({"ok": False, "query": "image-ocr",
                   "error": {"code": "bad_input", "message": "image-ocr --game-format must be single or double"}})
        return 2
    if not img1 or not img2:
        emit_json({"ok": False, "query": "image-ocr",
                   "error": {"code": "need_two_images", "message": team_image_ocr.ERROR_MESSAGES["need_two_images"]}})
        return 2
    try:
        raw_pair = [Path(img1).read_bytes(), Path(img2).read_bytes()]
    except OSError as exc:
        emit_json({"ok": False, "query": "image-ocr",
                   "error": {"code": "invalid_image", "message": str(exc)}})
        return 1
    eng = team_image_ocr.shared_engine()
    if not eng.is_available():
        emit_json({"ok": False, "query": "image-ocr",
                   "error": {"code": "not_configured", "message": team_image_ocr.ERROR_MESSAGES["not_configured"]}})
        return 1
    try:
        res = eng.recognize_image_bytes(raw_pair)
    except team_image_ocr.TeamOcrError as exc:
        emit_json({"ok": False, "query": "image-ocr",
                   "error": {"code": exc.code, "message": str(exc)}})
        return 1
    if game_format:
        res["format"] = game_format
    emit_json(res)
    return 0


# Concise machine-readable CLI contract (`team.py schema`).
TEAM_SCHEMA = {
    "skill": "pokemon-champions-team",
    "contract": "references/schema.md",
    "input": "team-json or Showdown text; member: {species|name, ability, item, nature, "
             "spread:{hp,atk,def,spa,spd,spe}, moves:[str], tera, completeness}",
    "stat_keys": ["hp", "atk", "def", "spa", "spd", "spe"],
    "ruleset": (lambda rs: {
        "rule": rs.rule,
        "sp_per_stat_cap": rs.sp_per_stat_cap,
        "sp_total_cap": rs.sp_total_cap,
        "team_size": [rs.team_min, rs.team_max],
        "species_clause": rs.species_clause,
        "item_clause": rs.item_clause,
        "moves_per_pokemon": rs.moves_per_pokemon,
    })(get_ruleset()),
    "operation_groups": {
        "parse": "parse <file> [--format single|double] [--output json|md]",
        "import": "import code|code-status|image-ocr [...] [--format single|double] [--output json]",
        "ground": "ground frame|repset|observed|landscape|counters|ko-scan|oppmatrix [...] [--format single|double] [--output json|md]",
        "inspect": "inspect validate|diagnose|review|try|slate-evaluate|fill|replace|type-matchup|rules-facts|bring-sheet [...] [--output json|md]",
        "sim": "sim matchup|select|scenario|threshold|lead-probe [...] [--output json|md]",
        "tune": "tune <file> [...] [--output json|md] | tune speed-ladder <species> [--format single|double] [--output json|md]",
        "library": "library search|show|topmeta|field-buckets [...] [--format single|double] [--output json|md]",
    },
    "commands": {
        "parse": "<file> [--game-format single|double] -> canonical team-json",
        "validate": "<file> [--context ctx.json] -> legality verdict (valid|invalid|unknown)",
        "diagnose": "<file> [--aspect defense|offense|speed|roles|all] [--context ctx.json] [--with-check [--top-k N]]",
        "matchup": "<file> [--context ctx.json] [--top-k 1..60] [--opponents roster.json | --field-pool bucket] [--conditions field.json] [--as-checks] [--view full|summary]",
        "select": "<file> [--context ctx.json] [--with-check [--top-k N]] [--opponents roster.json | --field-pool bucket] [--conditions field.json] [--require-no-c0] [--must-cover SP...] [--require-member SLOT|SP...] [--active-mega SP|none]",
        "tune": "<file> --context benchmarks.json | <cell-spec.json> --from-cell | <frontier-spec.json|team.json> --frontier [--top-k N] [--opponents roster.json | --field-pool bucket] [--conditions field.json]",
        "threshold": "<threshold.json> -> legal SP cliffs across nature/item lanes",
        "scenario": "<scenario.json> -> single interaction calc over cached builds + overrides",
        "speed-ladder": "<species> --game-format single|double [--set JSON] [--conditions JSON] [--limit N] [--opponent-ranges]",
        "counters": "<species|variant-id> --game-format single|double [--top-n N] [--view summary]",
        "ko-scan": "<species|variant-id> --game-format single|double [--top-n N] [--direction both|attacking|defending]",
        "type-matchup": "[--attack-type TYPE] [--pokemon NAME | --types TYPE...] [--ability NAME]",
        "rules-facts": "-> current regulation ruleset and pick sizes",
        "repset": "<species> --game-format single|double [--season M-x] [--max-clusters N]",
        "oppmatrix": "<species|--all> --game-format single|double [--vs <defender>] [--season M-x] [--as-checks]",
        "topmeta": "--game-format single|double [--scope season|rule|high] [--species A B]",
        "landscape": "--game-format single|double [--season M-x] [--context ctx.json] [--species A B] [--limit N] [--aspects offense defense] [--scope high]",
        "search": "--game-format single|double [--query JSON | --where JSON | --species/--has-move/--has-item/--has-ability] [--season M-x|all] [--limit N] [--collapse]",
        "show": "<team-id> [--game-format single|double] [--season M-x]",
        "observed": "--game-format single|double [--context ctx.json] [--species A B] [--order overlap|tier|recent|diversity] [--limit N]",
        "fill": "<file> --context need.json [--slot N]",
        "replace": "<file> --context replace.json [--with-check [--top-k N]]",
        "review": "<team.json> [--context ctx.json] [--focus targets.json] [--top-k N] [--opponents roster.json --conditions field.json] [--view summary|full]",
        "try": "<team.json> --changes changes.json [review options]",
        "frame": "--game-format single|double [--context ctx.json] [--species A B] [--season M-x] [--draw N --seed INT --seen-teams teams.json]",
        "slate-evaluate": "<slate.json> [--top-k N] [--frame-output frame.json] [--view full|summary]",
        "code": "<public-code> [--cache-only]",
        "team-code": "<public-code> [--cache-only] (alias of code)",
        "code-status": "-> team-code lookup configuration status",
        "image-ocr": "<ability-img> <stats-img> [--game-format single|double] -> team-ocr.v1 JSON",
        "bring-sheet": "<artifact.json> [--team team.json] [--candidate N] [--notes TEXT|FILE] [--format md|json] -> deterministic pre-match Bring Sheet with 5-tuple watermark",
        "field-buckets": "--game-format single|double [--season M-x] [--limit 1..12] -> sanitized frequency-weighted built-in field buckets",
        "session": "<spec.json> | --spec <JSON-array|-> -> in-memory batch execution with {$ref} support",
        "vocab": "-> enumerated roles and build-context vocabularies",
        "schema": "-> this contract",
    },
}


def _matchup_top_k(s: str) -> int:
    try:
        return normalize_top_k(s)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from e


def _positive_int(s: str) -> int:
    v = int(s)
    if v < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1 (got {v})")
    return v


def _vocab_dict() -> dict[str, Any]:
    from diagnose import _ROLE_LABELS
    return {
        "roles": dict(_ROLE_LABELS),
        "exclude_tactics": sorted(contracts.EXCLUDE_TACTICS),
        "style_lean": sorted(contracts.STYLE_LEAN),
        "meta_conformance": sorted(contracts.META_CONFORMANCE),
        "mega_posture": sorted(contracts.MEGA_POSTURE),
        "variance_tolerance": sorted(contracts.VARIANCE_TOLERANCE),
        "completeness": sorted(contracts.COMPLETENESS),
        "benchmark_kinds": sorted(contracts.BENCHMARK_KINDS),
    }


def cmd_vocab(fmt: str) -> int:
    v = _vocab_dict()
    if fmt == "json":
        emit_json(v)
        return 0
    lines = [f"# {i18n.t('vocab_title')}", "", f"## {i18n.t('vocab_roles')} (need.role)"]
    lines += [f"- `{k}` — {label}" for k, label in v["roles"].items()]
    for key in ("exclude_tactics", "style_lean", "meta_conformance", "mega_posture", "variance_tolerance"):
        lines.append(f"\n## {key}")
        lines.append("- " + ", ".join(v[key]))
    print("\n".join(lines))
    return 0


COMMAND_OPTIONS = {
    "review": {"context", "top_k", "focus", "opponents", "conditions", "view", "fail_on_verdict"},
    "try": {"context", "top_k", "focus", "opponents", "conditions", "changes", "view", "fail_on_verdict"},
    "type-matchup": {"attack_type", "pokemon", "types", "ability"},
    "rules-facts": set(),
    "threshold": set(),
    "scenario": set(),
    "ko-scan": {"game_format", "top_n", "direction"},
    "counters": {"game_format", "top_n"},
    "speed-ladder": {"game_format", "set", "conditions", "limit", "opponent_ranges"},
    "parse": {"game_format"},
    "validate": {"context"},
    "diagnose": {"context", "aspect", "with_check", "top_k", "focus"},
    "tune": {"context", "from_cell", "frontier", "top_k", "opponents", "conditions", "field_pool"},
    "select": {"context", "with_check", "top_k", "opponents", "conditions", "field_pool",
               "require_no_c0", "must_cover", "require_member", "active_mega"},
    "matchup": {"context", "top_k", "as_checks", "matchup_view", "opponents", "conditions", "field_pool"},
    "fill": {"context", "slot"},
    "replace": {"context", "with_check", "top_k"},
    "frame": {"context", "game_format", "season", "species", "draw", "seed", "seen_teams"},
    "slate-evaluate": {"top_k", "frame_output", "slate_view", "fail_on_verdict"},
    "landscape": {"context", "game_format", "season", "species", "limit", "aspects", "no_cache", "scope"},
    "observed": {"context", "game_format", "season", "species", "limit", "order", "seed", "seen_teams"},
    "repset": {"game_format", "season", "max_clusters"},
    "oppmatrix": {"game_format", "season", "species", "vs", "as_checks", "all"},
    "topmeta": {"game_format", "scope", "species"},
    "search": {"query", "where", "species", "has_move", "has_item", "has_ability",
               "game_format", "season", "limit", "collapse"},
    "show": {"game_format", "season"},
    "session": {"spec", "fail_on_verdict"},
    "schema": set(),
    "vocab": set(),
    "code": {"cache_only"},
    "team-code": {"cache_only"},
    "code-status": set(),
    "image-ocr": {"image2", "game_format"},
    "bring-sheet": {"candidate", "notes", "team"},
    "field-buckets": {"game_format", "season", "limit"},
}
VIEW_COMMANDS = team_views.COMMANDS | {"matchup", "slate-evaluate", "review", "try"}
for _command in VIEW_COMMANDS:
    COMMAND_OPTIONS[_command].add("view")
for _command in team_views.LIMITED_COMMANDS:
    COMMAND_OPTIONS[_command].add("summary_limit")


_GROUP_SUBCOMMANDS: dict[str, dict[str, str]] = {
    "import": {
        "code": "code",
        "code-status": "code-status",
        "image-ocr": "image-ocr",
    },
    "ground": {
        "frame": "frame",
        "repset": "repset",
        "observed": "observed",
        "landscape": "landscape",
        "counters": "counters",
        "ko-scan": "ko-scan",
        "oppmatrix": "oppmatrix",
    },
    "inspect": {
        "validate": "validate",
        "diagnose": "diagnose",
        "review": "review",
        "try": "try",
        "slate-evaluate": "slate-evaluate",
        "fill": "fill",
        "replace": "replace",
        "type-matchup": "type-matchup",
        "rules-facts": "rules-facts",
        "bring-sheet": "bring-sheet",
    },
    "sim": {
        "matchup": "matchup",
        "select": "select",
        "scenario": "scenario",
        "threshold": "threshold",
        "lead-probe": "lead-probe",
    },
    "tune": {
        "speed-ladder": "speed-ladder",
    },
    "library": {
        "search": "search",
        "show": "show",
        "topmeta": "topmeta",
        "field-buckets": "field-buckets",
    },
}

_SESSION_GROUP_OP_ALIAS: dict[str, str] = {
    f"{grp} {sub}": legacy
    for grp, mapping in _GROUP_SUBCOMMANDS.items()
    for sub, legacy in mapping.items()
    if legacy not in ("lead-probe", "code-status")
}

_JSON_ONLY_COMMANDS = frozenset({
    "review", "try", "type-matchup", "rules-facts", "scenario", "threshold", "topmeta",
    "observed", "slate-evaluate", "session", "schema", "code", "team-code", "code-status", "image-ocr",
})

_BATTLE_FORMAT_COMMANDS = frozenset({
    "parse", "image-ocr", "frame", "repset", "observed", "landscape", "counters",
    "ko-scan", "oppmatrix", "speed-ladder", "search", "show", "topmeta", "field-buckets",
})

_SHARED_NEW_FLAG_COMMANDS = frozenset({"parse", "tune", "vocab", "schema", "session"})

# Single-value options whose following token is an option argument, never a standalone flag.
_VALUE_TAKING_FLAGS = frozenset({
    "--lang", "--format", "--output", "--game-format", "--out", "--context", "--focus",
    "--opponents", "--field-pool", "--conditions", "--changes", "--frame-output", "--seen-teams", "--set",
    "--query", "--where", "--spec", "--season", "--aspect", "--direction", "--scope",
    "--order", "--view", "--matchup-view", "--slate-view", "--summary-limit", "--vs",
    "--slot", "--top-k", "--top-n", "--limit", "--max-clusters", "--draw", "--seed",
    "--candidate", "--notes", "--team", "--attack-type", "--pokemon", "--ability",
    "--active-mega", "--image2",
})


def _extract_flag_value(tokens: list[str], flag_name: str) -> tuple[str | None, list[str]]:
    """Pop ``--flag VALUE`` or ``--flag=VALUE`` from ``tokens`` before POSIX ``--``.

    Respects value-taking sibling options (so e.g. ``--notes --output=md`` keeps ``--output=md``
    as the value of ``--notes``), stops at ``--``, and fails closed (exit 2) on conflicting
    repeated occurrences of ``flag_name``.
    """
    values: list[str] = []
    kept: list[str] = []
    i = 0
    prefix = flag_name + "="
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            kept.extend(tokens[i:])
            break
        if tok == flag_name:
            if i + 1 >= len(tokens):
                raise _core_flags.FlagError("missing_flag_value", f"{flag_name} requires a value")
            values.append(tokens[i + 1])
            i += 2
            continue
        if tok.startswith(prefix):
            values.append(tok[len(prefix):])
            i += 1
            continue
        if tok in _VALUE_TAKING_FLAGS:
            kept.append(tok)
            if i + 1 < len(tokens):
                kept.append(tokens[i + 1])
                i += 2
            else:
                i += 1
            continue
        kept.append(tok)
        i += 1
    if not values:
        return None, kept
    distinct = list(dict.fromkeys(v.strip().lower() for v in values))
    if len(distinct) > 1:
        raise _core_flags.FlagError(
            "conflicting_flags",
            f"conflicting repeated {flag_name} values: {', '.join(values)}",
        )
    return values[0], kept


def _insert_before_double_dash(tokens: list[str], extra: list[str]) -> list[str]:
    """Append synthesized option flags BEFORE POSIX ``--`` so positional arguments stay intact."""
    if not extra:
        return list(tokens)
    try:
        sep = tokens.index("--")
    except ValueError:
        return [*tokens, *extra]
    return [*tokens[:sep], *extra, *tokens[sep:]]


def _cmd_lead_probe_cli(rest_tokens: list[str]) -> int:
    """Handle gated ``sim lead-probe`` without importing or bundling replay in public skills.

    Authorization is strictly host-controlled (`PCUI_ENABLE_REPLAY_API=1`); CLI callers cannot
    self-authorize via command-line flags.
    """
    import os as _os

    lp = argparse.ArgumentParser(prog="team.py sim lead-probe", allow_abbrev=False)
    lp.add_argument("file", nargs="?", help="lead-probe JSON spec file")
    lp.add_argument("--spec", help="inline JSON spec or - for stdin")
    lp.add_argument("--output", choices=["json", "md"], default="json")
    lp.add_argument("--out", help="save full canonical JSON output to file")
    lp.add_argument("--lang", choices=list(i18n.LANGS))
    try:
        raw_out, cleaned_tokens = _extract_flag_value(rest_tokens, "--output")
    except _core_flags.FlagError as exc:
        print(f"error: {exc.message}", file=sys.stderr)
        return exc.exit_code
    parse_tokens = _insert_before_double_dash(cleaned_tokens, ["--output", raw_out]) if raw_out is not None else cleaned_tokens
    lns = lp.parse_args(parse_tokens)
    i18n.set_lang(lns.lang)
    if lns.output != "json":
        lp.error("sim lead-probe only supports --output json")
    if lns.file and lns.spec is not None:
        lp.error("sim lead-probe accepts a spec file OR --spec, not both")
    if not lns.file and lns.spec is None:
        lp.error("sim lead-probe requires a spec file or --spec <JSON|->")

    authorized = _os.environ.get("PCUI_ENABLE_REPLAY_API", "").strip() == "1"
    if not authorized:
        emit_json(_core_errors.error_payload(
            "replay_host_unauthorized",
            "sim lead-probe requires an authorized replay Showdown host (host must set PCUI_ENABLE_REPLAY_API=1)",
            query="sim lead-probe",
        ))
        return _core_errors.EXIT_ERROR

    try:
        from pcui.replay.lead_probe import run_lead_probe  # type: ignore[import-not-found]
        from pcui.replay.state import ReplayInputError  # type: ignore[import-not-found]
    except ImportError:  # public skill installs intentionally exclude pcui.replay
        emit_json(_core_errors.error_payload(
            "replay_host_unavailable",
            "sim lead-probe requires the private R3'-verified Showdown replay host (not bundled in public skill packages)",
            query="sim lead-probe",
        ))
        return _core_errors.EXIT_ERROR
    except Exception as exc:  # noqa: BLE001 — surface genuine host errors instead of mislabeling
        emit_json(_core_errors.error_payload(
            "replay_host_error",
            f"failed to initialize replay host: {exc}",
            query="sim lead-probe",
        ))
        return _core_errors.EXIT_ERROR

    try:
        if lns.spec is not None:
            raw_text = sys.stdin.read().lstrip("\ufeff") if lns.spec == "-" else lns.spec.lstrip("\ufeff")
        else:
            raw_text = Path(lns.file).read_text(encoding="utf-8-sig")
        spec_obj = json.loads(raw_text)
    except (OSError, ValueError) as exc:
        emit_json(_core_errors.error_payload("bad_input", f"cannot read lead-probe spec: {exc}", query="sim lead-probe"))
        return _core_errors.EXIT_USAGE

    try:
        inputs = [lns.file] if lns.file else []
        protect_inputs(lns.out, inputs)
    except (ValueError, OSError) as exc:
        lp.error(str(exc))

    try:
        result = run_lead_probe(spec_obj)
    except ReplayInputError as exc:
        emit_json(_core_errors.error_payload(exc.code, str(exc), query="sim lead-probe"))
        return _core_errors.EXIT_USAGE
    except Exception as exc:  # noqa: BLE001
        emit_json(_core_errors.error_payload("lead_probe_failed", str(exc), query="sim lead-probe"))
        return _core_errors.EXIT_ERROR

    try:
        with output_options(lns.out, command="lead-probe"):
            emit_json(result)
    except (OutputError, OSError) as exc:
        emit_json(_core_errors.error_payload("bad_input", str(exc), query="out"))
        return _core_errors.EXIT_ERROR
    return _core_errors.EXIT_OK


def _has_help_flag(tokens: list[str]) -> bool:
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            return False
        if tok in ("-h", "--help"):
            return True
        if tok in _VALUE_TAKING_FLAGS:
            i += 2
            continue
        i += 1
    return False


def _rewrite_cli_argv(raw_argv: list[str]) -> tuple[list[str], int | None]:
    """Pure translator from six-group invocations and unified ``--format``/``--output`` flags
    to legacy argv (zero I/O or execution side effects).

    Returns ``(effective_argv, early_exit_code)``. For ``sim lead-probe``, returns a sentinel
    argv ``["__lead_probe__", ...]`` executed by ``main()``.
    """
    prefix_tokens: list[str] = []
    idx = 0
    while idx < len(raw_argv):
        tok = raw_argv[idx]
        if tok == "--lang" and idx + 1 < len(raw_argv):
            prefix_tokens.extend([tok, raw_argv[idx + 1]])
            idx += 2
            continue
        if tok.startswith("--lang="):
            prefix_tokens.append(tok)
            idx += 1
            continue
        break

    if idx >= len(raw_argv):
        return raw_argv, None

    head = raw_argv[idx]
    tail = raw_argv[idx + 1:]

    # 1. Six operation groups (`import`, `ground`, `inspect`, `sim`, `library`, and `tune speed-ladder`)
    is_group_dispatch = False
    target_cmd: str | None = None
    rest: list[str] = []

    if head in ("import", "ground", "inspect", "sim", "library"):
        is_group_dispatch = True
        if tail and tail[0] in ("-h", "--help"):
            allowed = ", ".join(sorted(_GROUP_SUBCOMMANDS[head]))
            print(
                f"usage: team.py {head} <subcommand> [options]\n"
                f"subcommands: {allowed}\n"
                f"unified flags: --format single|double (battle format where supported), --output json|md"
            )
            return raw_argv, 0
        if not tail or tail[0].startswith("-"):
            allowed = ", ".join(sorted(_GROUP_SUBCOMMANDS[head]))
            print(f"error: operation group '{head}' requires a subcommand: {allowed}", file=sys.stderr)
            return raw_argv, _core_errors.EXIT_USAGE
        sub = tail[0]
        if sub not in _GROUP_SUBCOMMANDS[head]:
            allowed = ", ".join(sorted(_GROUP_SUBCOMMANDS[head]))
            print(f"error: unknown subcommand '{head} {sub}'; expected one of: {allowed}", file=sys.stderr)
            return raw_argv, _core_errors.EXIT_USAGE
        target_cmd = _GROUP_SUBCOMMANDS[head][sub]
        rest = tail[1:]
    elif head == "tune" and tail and tail[0] == "speed-ladder":
        is_group_dispatch = True
        target_cmd = "speed-ladder"
        rest = tail[1:]

    if is_group_dispatch and target_cmd is not None:
        if target_cmd == "lead-probe":
            return ["__lead_probe__", *prefix_tokens, *rest], None
        if _has_help_flag(rest):
            return [*prefix_tokens, target_cmd, *rest], None
        try:
            raw_fmt, rest = _extract_flag_value(rest, "--format")
            raw_out, rest = _extract_flag_value(rest, "--output")
            raw_gf, rest = _extract_flag_value(rest, "--game-format")
            if raw_fmt is not None and target_cmd not in _BATTLE_FORMAT_COMMANDS:
                raise _core_flags.FlagError(
                    "unsupported_battle_format_flag",
                    f"{head} {target_cmd} does not accept --format; use --output json|md for output format",
                )
            supported = ("json",) if target_cmd in _JSON_ONLY_COMMANDS else ("json", "md")
            resolved = _core_flags.resolve_new_entry_flags(
                raw_format=raw_fmt,
                raw_output=raw_out,
                raw_game_format=raw_gf,
                supported_outputs=supported,
                default_output="json",
            )
        except _core_flags.FlagError as exc:
            print(f"error: {exc.message}", file=sys.stderr)
            return raw_argv, exc.exit_code

        extra: list[str] = []
        if resolved.battle_format is not None:
            extra.extend(["--game-format", resolved.battle_format])
        if target_cmd not in _JSON_ONLY_COMMANDS:
            extra.extend(["--format", resolved.output_format])
        return [*prefix_tokens, target_cmd, *_insert_before_double_dash(rest, extra)], None

    # 2. Shared top-level commands (`parse`, `tune`, `vocab`, `schema`, `session`) supporting unified flags
    if head in _SHARED_NEW_FLAG_COMMANDS and not _has_help_flag(tail):
        has_new_hint = False
        i_t = 0
        while i_t < len(tail):
            t = tail[i_t]
            if t == "--":
                break
            if t == "--output" or t.startswith("--output="):
                has_new_hint = True
                break
            if t.startswith("--format="):
                if t[len("--format="):].strip().lower() in _core_flags.BATTLE_FORMATS:
                    has_new_hint = True
                    break
                i_t += 1
                continue
            if t == "--format":
                if i_t + 1 < len(tail) and tail[i_t + 1].strip().lower() in _core_flags.BATTLE_FORMATS:
                    has_new_hint = True
                    break
                i_t += 2
                continue
            if t in _VALUE_TAKING_FLAGS:
                i_t += 2
                continue
            i_t += 1
        if has_new_hint:
            try:
                raw_fmt, rest_tail = _extract_flag_value(tail, "--format")
                raw_out, rest_tail = _extract_flag_value(rest_tail, "--output")
                raw_gf, rest_tail = _extract_flag_value(rest_tail, "--game-format")
                if head != "parse" and raw_fmt is not None and raw_fmt.strip().lower() in _core_flags.BATTLE_FORMATS:
                    raise _core_flags.FlagError(
                        "unsupported_battle_format_flag",
                        f"{head} does not accept --format {raw_fmt!r}; use --output json|md",
                    )
                is_json_only = head in _JSON_ONLY_COMMANDS or (head == "tune" and "--from-cell" in rest_tail)
                supported = ("json",) if is_json_only else ("json", "md")
                resolved = _core_flags.dispatch_shared_entry_flags(
                    raw_format=raw_fmt,
                    raw_output=raw_out,
                    raw_game_format=raw_gf,
                    supported_outputs=supported,
                    legacy_default_output="json" if is_json_only else "md",
                    new_default_output="json",
                )
            except _core_flags.FlagError as exc:
                print(f"error: {exc.message}", file=sys.stderr)
                return raw_argv, exc.exit_code

            extra = []
            if resolved.battle_format is not None:
                extra.extend(["--game-format", resolved.battle_format])
            if not is_json_only:
                extra.extend(["--format", resolved.output_format])
            return [*prefix_tokens, head, *_insert_before_double_dash(rest_tail, extra)], None

    return raw_argv, None


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    effective_argv, early_rc = _rewrite_cli_argv(raw_argv)
    if early_rc is not None:
        return early_rc
    if effective_argv and effective_argv[0] == "__lead_probe__":
        return _cmd_lead_probe_cli(effective_argv[1:])

    p = argparse.ArgumentParser(description=i18n.t('team_cli_description'), allow_abbrev=False)
    p.add_argument("--lang", choices=list(i18n.LANGS),
                   help="output language for md labels/errors (default: env POKEMON_CHAMPIONS_LANG or en)")
    p.add_argument("command", choices=sorted(COMMAND_OPTIONS))
    p.add_argument("--cache-only", action="store_true", help="code/team-code: use shared cache without network")
    p.add_argument("--all", action="store_true", help="oppmatrix: explicitly request the entire matrix")
    p.add_argument("--fail-on-verdict", action="store_true",
                   help="return exit 1 for a negative verdict; unusable input returns 2")
    p.add_argument("--out", help="save the FULL canonical JSON artifact once; stdout may use a compact view")
    p.add_argument("--view", choices=["full", "summary", "brief"], help="JSON display projection; --out always saves full evidence")
    p.add_argument("--summary-limit", type=_positive_int, default=6,
                   help="summary only: table/panel display limit (default 6)")
    p.add_argument("--spec", help="session: inline JSON array, or - to read it from stdin")
    p.add_argument("--no-cache", action="store_true", help="landscape: bypass local cache")
    p.add_argument("file", nargs="?",
                   help="team-json/Showdown file; species for repset/oppmatrix/speed-ladder/counters/ko-scan; "
                        "team id for show; public code for code/team-code; first screenshot for image-ocr")
    p.add_argument("extra_files", nargs="*", help=argparse.SUPPRESS)
    p.add_argument("--image2", help="image-ocr: second screenshot when not passed positionally")
    p.add_argument("--candidate", type=int, help="bring-sheet: zero-based candidate index for slate-evaluate artifacts")
    p.add_argument("--notes", help="bring-sheet: optional user handwritten notes text or file path (separated from deterministic facts)")
    p.add_argument("--team", help="bring-sheet: optional original team-json path when source artifact omits embedded team sets")
    p.add_argument("--format", choices=["md", "json"], default="md")
    p.add_argument("--context", help="build-context JSON file (intent/constraints)")
    p.add_argument("--changes", help="try: JSON list of {slot,set}")
    p.add_argument("--focus", help="review/try/diagnose: JSON {opponents:[species],members:[species|zero-based slot]}")
    p.add_argument("--slot", type=int, help="fill: zero-based replacement slot")
    p.add_argument("--opponents", help="matchup/select/review/try: team-json roster of 1..6 opponents")
    p.add_argument("--field-pool", dest="field_pool", help="matchup/select/tune --frontier: weighted field bucket JSON/text or file")
    p.add_argument("--from-cell", action="store_true", help="tune: derive threshold lanes and trial changes from a review cell")
    p.add_argument("--frontier", action="store_true", help="tune: 66-SP speed-conditioned decomposable Pareto frontier scan and flip ledger")
    p.add_argument("--attack-type", help="type-matchup: attacking type")
    p.add_argument("--pokemon", help="type-matchup: defending Pokemon")
    p.add_argument("--types", nargs="+", help="type-matchup: one or two defending types")
    p.add_argument("--ability", help="type-matchup: stated defending ability")
    p.add_argument("--set", help="speed-ladder: stated configuration as JSON or file")
    p.add_argument("--conditions", help="matchup/select/review/try/speed-ladder: field conditions JSON or file")
    p.add_argument("--opponent-ranges", action="store_true", help="speed-ladder: include observed speed distributions")
    p.add_argument("--top-n", type=_positive_int, help="counters/ko-scan: usage-rank scope, 1..60 (default 30)")
    p.add_argument("--direction", choices=ko_scan.DIRECTIONS, default="both", help="ko-scan: attacking, defending or both")
    p.add_argument("--aspect", choices=["defense", "offense", "speed", "roles", "all"], default="all")
    p.add_argument("--aspects", nargs="+", choices=list(landscape.ASPECTS), default=None)
    p.add_argument("--top-k", type=_matchup_top_k, default=MATCHUP_TOP_K_DEFAULT,
                   help=f"matchup battery scope ({MATCHUP_TOP_K_MIN}..{MATCHUP_TOP_K_MAX}; default {MATCHUP_TOP_K_DEFAULT})")
    p.add_argument("--matchup-view", choices=["full", "summary", "brief"], default="full")
    p.add_argument("--slate-view", dest="slate_view", choices=["full", "summary", "brief"], default="full")
    p.add_argument("--as-checks", dest="as_checks", action="store_true")
    p.add_argument("--with-check", dest="with_check", action="store_true")
    p.add_argument("--require-no-c0", dest="require_no_c0", action="store_true",
                   help="select: keep only lineups with no C0 opponent floor (requires verified complete CHECK evidence)")
    p.add_argument("--must-cover", dest="must_cover", nargs="*",
                   help="select: opponent species that must reach C1/C2 floor in the lineup")
    p.add_argument("--require-member", dest="require_member", nargs="*",
                   help="select: zero-based slot indices or species/Mega forms that must be in the lineup")
    p.add_argument("--active-mega", dest="active_mega",
                   help="select: required active Mega form/species, or 'none' (un-Mega'd stone holders stay unverified)")
    p.add_argument("--game-format", choices=["single", "double"])
    p.add_argument("--vs", help="oppmatrix: defender species")
    p.add_argument("--scope", choices=list(topmeta.SCOPES))
    p.add_argument("--draw", type=int, help="frame: number of weighted, low-overlap frame ids to draw")
    p.add_argument("--seed", type=int, help="reproducible frame draw or observed diversity tie order")
    p.add_argument("--seen-teams", help="frame draw/observed diversity: previously shown team-json")
    p.add_argument("--frame-output", dest="frame_output", help="slate-evaluate: frame output JSON for core-bearer binding")
    p.add_argument("--season", help="exact season partition (or `all` for search)")
    p.add_argument("--max-clusters", type=_positive_int, default=3)
    p.add_argument("--query", help="search: JSON slot query")
    p.add_argument("--where", help="search: boolean AND/OR/NOT JSON query")
    p.add_argument("--species", nargs="*", help="search/observed/landscape/frame: species filter")
    p.add_argument("--has-move", nargs="*")
    p.add_argument("--has-item", nargs="*")
    p.add_argument("--has-ability", nargs="*")
    p.add_argument("--limit", type=int)
    p.add_argument("--order", choices=list(observed.ORDERS))
    p.add_argument("--collapse", action="store_true")
    ns = p.parse_args(effective_argv)
    i18n.set_lang(getattr(ns, "lang", None))
    if ns.extra_files:
        if ns.command == "image-ocr" and len(ns.extra_files) == 1 and not ns.image2:
            ns.image2 = ns.extra_files[0]
        else:
            p.error(f"unrecognized extra positional arguments: {' '.join(ns.extra_files)}")
    opt_tokens = effective_argv[:effective_argv.index("--")] if "--" in effective_argv else effective_argv
    supplied = {p._option_string_actions[token.split("=", 1)[0]].dest
                for token in opt_tokens if token.split("=", 1)[0] in p._option_string_actions}
    ns._supplied = supplied
    unused = supplied - COMMAND_OPTIONS[ns.command] - {"lang", "format", "out"}
    if unused:
        p.error(f"{ns.command} does not consume: " + ", ".join("--" + k.replace("_", "-") for k in sorted(unused))
                + "; see team.py schema for supported options")
    if ns.command == "tune" and not ns.frontier and (supplied & {"top_k", "opponents", "conditions", "field_pool"}):
        p.error("--top-k/--opponents/--conditions/--field-pool on tune require --frontier")
    json_only = {"review", "try", "type-matchup", "rules-facts", "scenario", "threshold", "topmeta",
                 "observed", "slate-evaluate", "session", "schema", "code", "team-code", "code-status", "image-ocr"}
    if ns.command == "tune" and ns.from_cell:
        json_only.add("tune")
    if ns.command in json_only and (("format" in supplied and ns.format != "json")
                                   or (ns.command == "topmeta" and "lang" in supplied)):
        print(f"{ns.command} emits canonical JSON only; --lang does not translate JSON and --format md "
              "cannot select Markdown. Use --format json.", file=sys.stderr)
    no_file = {"type-matchup", "rules-facts", "topmeta", "frame", "landscape", "observed", "schema", "vocab", "code-status", "search", "field-buckets"}
    if ns.file and ns.command in no_file:
        p.error(f"{ns.command} does not take a positional file/species; see team.py schema")
    if ns.command == "oppmatrix" and ns.species is not None:
        if ns.file or len(ns.species) != 1:
            p.error("oppmatrix accepts one attacker: use oppmatrix Garchomp or --species Garchomp")
        ns.file = ns.species[0]
    if ns.command in {"diagnose", "select", "replace"} and "top_k" in supplied and not any((ns.with_check, ns.focus, ns.opponents, ns.field_pool, ns.conditions, ns.require_no_c0, ns.must_cover)):
        p.error("--top-k needs --with-check for diagnose/select/replace; otherwise no matchup battery runs")
    if ns.command == "session" and ns.file and ns.spec is not None:
        p.error("session accepts a spec file OR --spec, not both")
    if ns.out is not None and not ns.out:
        p.error("--out must be a nonempty file path")
    if ns.out and ns.format != "json" and ns.command not in json_only:
        p.error("--out saves a JSON artifact; add --format json (or --output json)")
    if ns.view and ns.format != "json" and ns.command not in json_only:
        p.error("--view selects a JSON projection; add --format json (or --output json)")
    legacy_view = "matchup_view" if ns.command == "matchup" else "slate_view"
    if ns.view and legacy_view in supplied and ns.view != getattr(ns, legacy_view):
        p.error("conflicting --view and legacy view flags; use one projection")
    if "summary_limit" in supplied and ns.view not in ("summary", "brief"):
        p.error("--summary-limit requires --view summary|brief")
    inputs = [getattr(ns, field) for field in FILE_FIELDS - {"file"} if getattr(ns, field, None)
              and not (field in {"set", "conditions", "field_pool"} and getattr(ns, field).lstrip().startswith("{"))
              and not (field in {"notes", "field_pool"} and "\n" in str(getattr(ns, field)))]
    if (ns.file and ns.command not in {"repset", "speed-ladder", "counters", "ko-scan", "oppmatrix", "show", "code", "team-code"}
            and not (ns.command == "parse" and ns.file == "-")
            and not (ns.command == "session" and ns.file.lstrip().startswith(("[", "{")))):
        inputs.append(ns.file)
    try:
        protect_inputs(ns.out, inputs)
    except (ValueError, OSError) as exc:
        p.error(str(exc))
    if ns.out is None:
        reused_rc = _try_local_daemon_dispatch(ns, json_only)
        if reused_rc is not None:
            return reused_rc
    try:
        cmd_key = "code" if ns.command == "team-code" else ns.command
        with output_options(ns.out, command=cmd_key, view=ns.view, limit=ns.summary_limit):
            return _dispatch_cli(ns, p)
    except OutputError as exc:
        emit_json({"ok": False, "query": "out", "error": {"code": "bad_input", "message": str(exc)}})
        return 1


def _load_local_reuse_module():
    """Locate `pcui.local_reuse` when `frontend/bridge` is co-installed; None for standalone skills."""
    import importlib
    import importlib.util
    try:
        return importlib.import_module("pcui.local_reuse")
    except ImportError:
        pass
    try:
        bridge_dir = Path(__file__).resolve().parents[4] / "frontend" / "bridge"
        if not (bridge_dir / "pcui" / "local_reuse.py").is_file():
            return None
        added = False
        if str(bridge_dir) not in sys.path:
            sys.path.insert(0, str(bridge_dir))
            added = True
        try:
            return importlib.import_module("pcui.local_reuse")
        except Exception:
            if added:
                try:
                    sys.path.remove(str(bridge_dir))
                except ValueError:
                    pass
            return None
    except Exception:
        return None


def _inline_json_arg(raw_val: Any) -> tuple[bool, Any]:
    """Convert a JSON dict/list, inline JSON string, or local JSON file path into an inline JSON object.

    Returns `(True, inline_obj)` ONLY when `inline_obj` is a `dict` or `list` (never Showdown text);
    otherwise returns `(False, None)` so the caller falls back to local execution.
    """
    if raw_val is None:
        return True, None
    if isinstance(raw_val, (dict, list)):
        return True, raw_val
    if not isinstance(raw_val, str) or not raw_val.strip():
        return False, None
    cleaned = raw_val.lstrip("\ufeff")
    stripped = cleaned.lstrip()
    if stripped.startswith(("{", "[")) and not Path(raw_val).is_file():
        try:
            parsed = json.loads(cleaned)
            return (True, parsed) if isinstance(parsed, (dict, list)) else (False, None)
        except ValueError:
            return False, None
    p = Path(raw_val)
    if not p.is_file():
        return False, None
    try:
        parsed = json.loads(p.read_text(encoding="utf-8-sig"))
        return (True, parsed) if isinstance(parsed, (dict, list)) else (False, None)
    except (OSError, ValueError):
        return False, None


def _try_local_daemon_dispatch(ns, json_only: set[str]) -> int | None:
    """Fast-path local `pcui serve` reuse for read-only JSON commands & `session` batches.

    Zero overhead (<0.05ms) when `daemon.json` is absent, disabled via `PCUI_DISABLE_LOCAL_REUSE=1`,
    or running under pytest / custom data-directory overrides. Falls back cleanly (`None`) on any
    unsupported flag, Showdown text input, `$ref` pointer, or daemon identity mismatch.
    """
    import io
    import os

    if os.environ.get("PCUI_DISABLE_LOCAL_REUSE", "").strip().lower() in ("1", "true", "yes", "on"):
        return None
    force_in_test = os.environ.get("PCUI_FORCE_LOCAL_REUSE", "").strip() == "1"
    if not force_in_test:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return None
        for env_override in ("CHAMP_TEAM_DATA", "CHAMP_OPPCACHE", "CHAMP_TOPMETA", "CHAMP_LANDSCAPE_CACHE"):
            if os.environ.get(env_override):
                return None

    is_json_output = ns.format == "json" or ns.command in json_only
    if not is_json_output:
        return None

    data_root = Path(os.environ.get("PCUI_DATA_DIR") or (Path.home() / ".pokemon-champions"))
    if not (data_root / "daemon.json").is_file():
        return None

    lr = _load_local_reuse_module()
    if lr is None:
        return None

    supplied = getattr(ns, "_supplied", set())

    # 1. Batch `session` reuse (`team.py session --spec -` / `--spec '[...]'` / `spec.json`)
    if ns.command == "session":
        captured_stdin: str | None = None
        try:
            if ns.spec is not None:
                if ns.spec == "-":
                    captured_stdin = sys.stdin.read()
                    raw_text = captured_stdin.lstrip("\ufeff")
                else:
                    raw_text = ns.spec.lstrip("\ufeff")
            elif ns.file and ns.file.lstrip("\ufeff").lstrip().startswith(("[", "{")):
                raw_text = ns.file.lstrip("\ufeff")
            elif ns.file:
                raw_text = Path(ns.file).read_text(encoding="utf-8-sig")
            else:
                return None
            spec = json.loads(raw_text)
        except (OSError, ValueError):
            if captured_stdin is not None:
                sys.stdin = io.StringIO(captured_stdin)
            return None

        def _restore_stdin() -> None:
            if captured_stdin is not None:
                sys.stdin = io.StringIO(captured_stdin)

        if not isinstance(spec, list) or not spec or len(spec) > lr.LOCAL_CLI_SESSION_MAX_OPS:
            _restore_stdin()
            return None

        orig_ops: list[Any] = []
        inlined_ops: list[dict[str, Any]] = []
        for step in spec:
            if not isinstance(step, dict) or "out" in step:
                _restore_stdin()
                return None
            norm_op = lr.normalize_cli_op_name(step.get("op"))
            if norm_op is None or norm_op not in lr.LOCAL_CLI_OP_WHITELIST:
                _restore_stdin()
                return None
            if lr._contains_json_ref(step):
                _restore_stdin()
                return None
            step_copy = dict(step)
            for f_key in lr.LOCAL_CLI_OP_FILE_FIELDS:
                if f_key in step_copy and step_copy[f_key] is not None:
                    ok_inline, inline_obj = _inline_json_arg(step_copy[f_key])
                    if not ok_inline:
                        _restore_stdin()
                        return None
                    step_copy[f_key] = inline_obj
            orig_ops.append(step.get("op"))
            inlined_ops.append(step_copy)

        res = lr.try_local_serve_session(inlined_ops)
        if res is None:
            _restore_stdin()
            return None
        entries = res.get("entries")
        if not isinstance(entries, list) or len(entries) != len(orig_ops):
            _restore_stdin()
            return None
        out_entries = [
            {**entry, "op": orig_op}
            for orig_op, entry in zip(orig_ops, entries)
        ]
        print(json.dumps(out_entries, ensure_ascii=False, separators=(",", ":")))
        failed = any(
            item.get("error") or item.get("rc", 1) != 0 or _result_failed(item.get("result"))
            for item in out_entries
        )
        return 1 if ns.fail_on_verdict and failed else 0

    # 2. Single read-only JSON command reuse
    cmd = ns.command
    if cmd not in lr.LOCAL_CLI_OP_WHITELIST:
        return None
    species_ops = {"repset", "speed-ladder", "counters", "ko-scan", "oppmatrix"}
    file_ops = {
        "validate", "diagnose", "review", "try", "slate-evaluate",
        "fill", "replace", "tune", "matchup", "select", "scenario", "threshold",
    }
    if cmd in (species_ops | file_ops) and not ns.file and not (cmd == "oppmatrix" and ns.all):
        return None

    params: dict[str, Any] = {}
    if cmd in species_ops:
        if ns.file:
            params["species"] = ns.file
    elif cmd in file_ops:
        ok_inline, inline_obj = _inline_json_arg(ns.file)
        if not ok_inline:
            return None
        params["file"] = inline_obj

    for f_key in ("context", "frame_output", "seen_teams", "set", "conditions", "changes", "focus", "opponents", "field_pool"):
        val = getattr(ns, f_key, None)
        if val is not None:
            ok_inline, inline_obj = _inline_json_arg(val)
            if not ok_inline:
                return None
            params[f_key] = inline_obj

    allowed_params = lr.LOCAL_CLI_OP_ALLOWED_PARAMS[cmd]
    scalar_fields = (
        "game_format", "season", "draw", "seed", "limit", "order", "scope",
        "vs", "top_n", "direction", "aspect", "slot", "candidate",
        "attack_type", "pokemon", "types", "ability", "active_mega",
        "must_cover", "require_member",
    )
    for s_key in scalar_fields:
        if s_key in allowed_params:
            val = getattr(ns, s_key, None)
            if val is not None:
                params[s_key] = val
    if cmd in ("frame", "observed") and ns.species is not None and "species" in allowed_params:
        params["species"] = list(ns.species)
    if "max_clusters" in allowed_params and "max_clusters" in supplied:
        params["max_clusters"] = ns.max_clusters
    if "top_k" in allowed_params and "top_k" in supplied:
        params["top_k"] = ns.top_k

    for b_key in ("with_check", "as_checks", "all", "opponent_ranges", "from_cell", "frontier", "require_no_c0", "fail_on_verdict"):
        if b_key in allowed_params and bool(getattr(ns, b_key, False)):
            params[b_key] = True

    eff_view = ns.view
    if eff_view is None and cmd == "matchup" and "matchup_view" in supplied:
        eff_view = ns.matchup_view
    elif eff_view is None and cmd == "slate-evaluate" and "slate_view" in supplied:
        eff_view = ns.slate_view
    if eff_view is not None and "view" in allowed_params:
        params["view"] = eff_view
    if "summary_limit" in supplied and "summary_limit" in allowed_params:
        params["summary_limit"] = ns.summary_limit

    res = lr.try_local_serve_op(cmd, params)
    if res is None:
        return None
    entry = res.get("entry")
    if not isinstance(entry, dict) or "rc" not in entry or entry.get("result") is None:
        return None
    print(json.dumps(entry["result"], ensure_ascii=False, separators=(",", ":")))
    return int(entry["rc"])


def _dispatch_cli(ns, p) -> int:
    if ns.command in {"code", "team-code", "code-status"}:
        import team_codes
        try:
            result = (team_codes.status() if ns.command == "code-status" else
                      team_codes.lookup(ns.file or "", network=not ns.cache_only))
        except team_codes.TeamCodeError as exc:
            emit_json(exc.result())
            return 0 if exc.code == "not_found" else 1
        emit_json(result)
        return 0
    if ns.command == "bring-sheet":
        return cmd_bring_sheet(ns.file, ns.format, candidate=ns.candidate, notes_arg=ns.notes, team_path=ns.team)
    if ns.command == "image-ocr":
        return cmd_image_ocr(ns.file, ns.image2, ns.game_format)
    if ns.command == "schema":
        emit_json(TEAM_SCHEMA)
        return 0
    if ns.command == "vocab":
        return cmd_vocab(ns.format)
    if not ns.file and ns.command not in ("type-matchup", "rules-facts", "oppmatrix", "topmeta", "search", "frame", "landscape", "observed", "vocab", "session", "field-buckets"):
        target = {"repset": "species (for command 'repset')",
                  "show": "team id (for command 'show')",
                  "fill": "team file (for command 'fill'; pass a partial or full team-json, plus --context containing need)",
                  "replace": "team file (for command 'replace'; pass the current team-json, plus --context containing replace)",
                  "tune": "team file (for command 'tune'; pass the current team-json, plus --context containing benchmarks)"}.get(
            ns.command, "file")
        p.error(f"the following arguments are required: {target} (for command '{ns.command}')")
    if ns.command == "parse":
        return cmd_parse(ns.file, ns.format, ns.game_format)
    if ns.command == "validate":
        return cmd_validate(ns.file, ns.format, ns.context)
    if ns.command == "diagnose":
        return cmd_diagnose(ns.file, ns.format, ns.aspect, ns.context, with_check=ns.with_check,
                            top_k=ns.top_k, focus_path=ns.focus)
    if ns.command == "tune":
        if ns.from_cell and ns.frontier:
            p.error("tune accepts --from-cell OR --frontier, not both")
        if ns.from_cell:
            if ns.context:
                p.error("tune --from-cell reads its bound report context; omit --context")
            return cmd_tune_cell(ns.file)
        if ns.frontier:
            tk = ns.top_k if "top_k" in getattr(ns, "_supplied", set()) else None
            return cmd_tune_frontier(ns.file, ns.format, context_path=ns.context, top_k=tk,
                                     opponents_path=ns.opponents, conditions_path=ns.conditions,
                                     field_pool_source=ns.field_pool)
        return cmd_tune(ns.file, ns.format, ns.context)
    if ns.command == "type-matchup":
        return cmd_type_matchup(ns.attack_type, ns.pokemon, ns.types, ns.ability)
    if ns.command == "rules-facts":
        return cmd_rules_facts()
    if ns.command == "speed-ladder":
        return cmd_speed_ladder(ns.file, ns.game_format, ns.set, ns.conditions, ns.limit, ns.opponent_ranges, ns.format)
    if ns.command == "counters":
        return cmd_counters(ns.file, ns.game_format, ns.top_n, ns.format)
    if ns.command == "ko-scan":
        return cmd_ko_scan(ns.file, ns.game_format, ns.top_n, ns.direction, ns.format)
    if ns.command == "scenario":
        return cmd_scenario(ns.file)
    if ns.command == "threshold":
        return cmd_threshold(ns.file)
    if ns.command in ("review", "try"):
        return cmd_review(ns.file, ns.context, top_k=ns.top_k, changes_path=ns.changes,
                          trial=ns.command == "try", view=ns.view or "summary", fail_on_verdict=ns.fail_on_verdict,
                          focus_path=ns.focus, opponents_path=ns.opponents, conditions_path=ns.conditions)
    if ns.command == "select":
        return cmd_select(ns.file, ns.format, ns.context, with_check=ns.with_check, top_k=ns.top_k,
                          opponents_path=ns.opponents, conditions_path=ns.conditions,
                          require_no_c0=ns.require_no_c0, must_cover=ns.must_cover,
                          require_member=ns.require_member, active_mega=ns.active_mega,
                          field_pool_source=ns.field_pool)
    if ns.command == "matchup":
        return cmd_matchup(ns.file, ns.format, ns.context, ns.top_k, as_checks=ns.as_checks,
                           view=ns.matchup_view, opponents_path=ns.opponents, conditions_path=ns.conditions,
                           field_pool_source=ns.field_pool)
    if ns.command == "field-buckets":
        return cmd_field_buckets(ns.game_format, ns.season, ns.limit if ns.limit is not None else 10, ns.format)
    if ns.command == "fill":
        return cmd_fill(ns.file, ns.format, ns.context, ns.slot)
    if ns.command == "frame":
        return cmd_frame(ns.format, ns.game_format, ns.season, ns.context, ns.species,
                         ns.draw, ns.seed, ns.seen_teams)
    if ns.command == "slate-evaluate":
        return cmd_slate_evaluate(ns.file, ns.format, ns.top_k, ns.frame_output, view=ns.slate_view,
                                  fail_on_verdict=ns.fail_on_verdict)
    if ns.command == "landscape":
        return cmd_landscape(ns.format, ns.game_format, ns.season, ns.context, ns.species, ns.limit,
                             ns.aspects, no_cache=ns.no_cache, population_scope=ns.scope)
    if ns.command == "observed":
        return cmd_observed(ns.format, ns.game_format, ns.season, ns.context, ns.species, ns.order, ns.limit,
                            ns.seed, ns.seen_teams)
    if ns.command == "replace":
        return cmd_replace(ns.file, ns.format, ns.context, with_check=ns.with_check, top_k=ns.top_k)
    if ns.command == "repset":
        return cmd_repset(ns.file, ns.game_format, ns.season, ns.max_clusters, ns.format)
    if ns.command == "oppmatrix":
        return cmd_oppmatrix(ns.file, ns.game_format, ns.season, ns.vs, ns.format,
                             as_checks=ns.as_checks, all_species=ns.all)
    if ns.command == "topmeta":
        return cmd_topmeta(ns.game_format, ns.scope, ns.species)
    if ns.command == "search":
        return cmd_search(ns.query, ns.species, ns.has_move, ns.has_item, ns.has_ability,
                          ns.game_format, ns.season, ns.limit, ns.collapse, ns.format, where=ns.where)
    if ns.command == "show":
        return cmd_show(ns.file, ns.game_format, ns.season, ns.format)
    if ns.command == "session":
        return cmd_session(ns.file, ns.spec, ns.fail_on_verdict)
    return 2


if __name__ == "__main__":
    # Every operator makes several sibling calls internally (dex facts, meta rows, ncp batteries),
    # and outside a session each one is a fresh interpreter+data load. Holding the siblings resident
    # for the life of the command is worth ~5x on a real operator (measured: `matchup --top-k 8` on a
    # 4-member doubles team, 18.1s -> 3.6s, byte-identical output). Sessions nest, so the `session`
    # batch op keeps managing its own; and the bridges still fall back to a one-shot subprocess on any
    # worker error, so this is a pure performance path.
    with worker.session():
        raise SystemExit(main())
