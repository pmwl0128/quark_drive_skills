#!/usr/bin/env python
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

from meta_common import (
    CACHE_DIR,
    EnvironmentResolutionError,
    current_state,
    details_path,
    ko_path,
    load_json,
    maybe_repair_cn,
    norm_panel,
    normalize,
    ranking_path,
    resolve_season_rule,
)

# Output-text i18n (md labels / error prose only; canonical JSON is never localized). Self-contained,
# unique module name so it can't collide with the sibling skills' own *_i18n modules on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import meta_i18n as i18n  # noqa: E402
import meta_topmeta  # noqa: E402
import meta_views  # noqa: E402

# The sibling dex skill is the naming authority. Rather than re-read its sqlite and reimplement name
# resolution, meta reuses champdex IN-PROCESS so resolution (incl. the conservative fuzzy fallback, now
# the dex default) lives in ONE place. Absent dex
# degrades to identity (names returned unchanged). Resolved relative to the installed skills root.
_DEX_SCRIPTS = Path(__file__).resolve().parents[2] / "pokemon-champions-dex" / "scripts"
try:
    if str(_DEX_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(_DEX_SCRIPTS))
    import champdex as _dex  # type: ignore
except Exception:                       # dex skill not installed alongside; degrade gracefully
    _dex = None

# panel name -> dex kind for display resolution (the dex is the naming authority for every kind,
# natures included now that the dex carries a natures table).
_KIND_BY_PANEL = {"moves": "move", "items": "item", "abilities": "ability", "partners": "pokemon",
                  "natures": "nature"}
_DEX_TABLE = {"pokemon": "pokemon", "move": "moves", "ability": "abilities", "item": "items"}

_DEX_CONN: Any = None


def _dex_conn() -> Any:
    """One cached read-only connection to the dex DB (the DB is read-only; safe for the session)."""
    global _DEX_CONN
    if _dex is None:
        return None
    if _DEX_CONN is None:
        try:
            _DEX_CONN = _dex.conn()
        except SystemExit:              # dex DB file missing
            return None
    return _DEX_CONN

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")


# Cached so a resident worker (worker.py / _serve.py) parses each panel file once per session
# instead of once per request. Callers treat the result as read-only. A one-shot process loads
# it once anyway, so the cache is harmless there.
@lru_cache(maxsize=None)
def _ranking_document(path: Path) -> dict[str, Any]:
    return load_json(path, {"rows": []})


def load_ranking_document(season: str, fmt: str) -> dict[str, Any]:
    return _ranking_document(ranking_path(season, fmt))


def load_ranking(season: str, fmt: str) -> list[dict[str, Any]]:
    return load_ranking_document(season, fmt).get("rows", [])


@lru_cache(maxsize=None)
def load_details(season: str, fmt: str) -> list[dict[str, Any]]:
    return load_json(details_path(season, fmt), {"rows": []}).get("rows", [])


@lru_cache(maxsize=None)
def load_ko(season: str, fmt: str) -> dict[str, Any]:
    """The whole KO file, not just its rows: `coverage` is part of the answer. It states which tiers
    were collected, so a caller never has to read an absent panel as "no KO moves exist"."""
    return load_json(ko_path(season, fmt), {})


def dex_resolve(name: str) -> tuple[set[str], dict[str, Any] | None]:
    """Resolve `name` through the dex (fuzzy by default) and return (aliases, resolution).

    `aliases` is every dex alias (any language) that shares a canonical with the resolved name, used to
    match a user query against panel rows stored in mixed languages. `resolution` is the dex fuzzy block
    — {match_type, score, distance, from} — but ONLY when the hit was a typo correction; an exact hit (or
    no dex) returns None, because there is nothing to flag. Surfacing this keeps meta honest with the dex
    rule that a fuzzy correction is never silent."""
    aliases = {name}
    resolution: dict[str, Any] | None = None
    c = _dex_conn()
    if c is None:
        return aliases, resolution
    try:
        rr = _dex.resolve_name(c, "pokemon", name)        # public exact -> Mega compose -> fuzzy order
        canon = rr.get("canonical")
        if not canon:
            return aliases, resolution
        aliases.add(canon)
        for row in c.execute("select alias from aliases where kind='pokemon' and canonical=?", (canon,)):
            if row["alias"]:
                aliases.add(str(row["alias"]))
        if rr.get("match_type") == "fuzzy":
            resolution = {"match_type": "fuzzy", "score": rr.get("score"),
                          "distance": rr.get("distance"), "from": normalize(name)}
    except Exception:
        pass
    return aliases, resolution


def dex_aliases(name: str) -> set[str]:
    """Back-compat thin wrapper: just the alias set (drops the resolution block)."""
    return dex_resolve(name)[0]


def dex_alias_norms_rich(text: str, kinds: tuple[str, ...]) -> tuple[set[str], dict[str, Any] | None]:
    """Like `dex_alias_norms` but ALSO returns the dex fuzzy block for the first kind that resolved the
    query as a TYPO correction — {kind, resolved (canonical), match_type, score, distance, from} — or
    None when every match was exact/alias (or no dex). `search` uses this to keep a fuzzy correction
    non-silent (the dex rule: an auto-correction is never silent), the way `detail`/`compare` do."""
    out = {normalize(text)}
    resolution: dict[str, Any] | None = None
    c = _dex_conn()
    if c is None or not text:
        return out, resolution
    for kind in kinds:
        try:
            rr = _dex.resolve_name(c, kind, text)
            canon = rr.get("canonical")
            if not canon:
                continue
            out.add(normalize(canon))
            for row in c.execute("select alias from aliases where kind=? and canonical=?", (kind, canon)):
                if row["alias"]:
                    out.add(normalize(str(row["alias"])))
            if resolution is None and rr.get("match_type") == "fuzzy":
                resolution = {"kind": kind, "resolved": canon, "match_type": "fuzzy",
                              "score": rr.get("score"), "distance": rr.get("distance"),
                              "from": normalize(text)}
        except Exception:
            continue
    return out, resolution


def dex_alias_norms(text: str, kinds: tuple[str, ...]) -> set[str]:
    """Normalized aliases of `text` across the given dex kinds, so a search --name in ANY language (or
    the canonical English the contract tells callers to use) matches a panel row stored only in Chinese
    + Japanese. The shipped move/item/ability panels carry no English, so without this an English query
    silently returns 0 (design promise: name lookups resolve through the dex, all three languages).
    Always includes the literal so a no-dex / unknown query still matches its own spelling."""
    return dex_alias_norms_rich(text, kinds)[0]


def dex_canonical_type(text: str) -> str:
    """The canonical (English) type for a type query in any language (飞行 / ひこう / Flying), so the
    --type filter matches the English type stored in the data. Falls back to the literal (English types
    pass through unchanged; an unknown value stays itself and simply matches nothing)."""
    c = _dex_conn()
    if c is None or not text:
        return text
    try:
        return _dex.resolve(c, "type", text) or text
    except Exception:
        return text


@lru_cache(maxsize=None)
def _dex_display(kind: str, text: str, lang: str = "zh") -> str | None:
    """Authoritative display for a name of a given dex kind via the dex (fuzzy-tolerant), or None when
    the dex is unavailable or the name doesn't resolve. `lang`: zh -> display_name, ja -> display_name_ja
    (falls back to the canonical English so a ja workbook never silently shows Chinese), en -> the
    English canonical (the join key itself)."""
    c = _dex_conn()
    if c is None or not text:
        return None
    try:
        rr = _dex.resolve_name(c, kind, text)
        canon = rr.get("canonical")
        if not canon:
            return None
        if lang == "en":
            return canon
        if lang == "ja":
            row = c.execute(f"select display_name_ja from {_DEX_TABLE[kind]} where canonical=?", (canon,)).fetchone()
            return (row["display_name_ja"] if row and row["display_name_ja"] else None) or canon
        row = c.execute(f"select display_name from {_DEX_TABLE[kind]} where canonical=?", (canon,)).fetchone()
        return row["display_name"] if row and row["display_name"] else None
    except Exception:
        return None


# Garbled-CN re-decode chain (mojibake from mixed source encodings) \u2014 tried only if the dex can't
# resolve the name as-is, since a re-decoded byte string sometimes matches a real alias.
_REDECODE = (("gbk", "big5"), ("gbk", "cp950"), ("gb18030", "big5"), ("gb18030", "cp950"),
             ("big5", "gbk"), ("cp950", "gbk"), ("big5", "gb18030"), ("cp950", "gb18030"))


def repair_display_name(name: Any, kind: str | None = None, lang: str = "zh") -> str:
    """Best display for a scraped name in `lang` (zh/ja/en). Asks the dex (the naming authority) for the
    canonical display of the given kind, fuzzy-tolerant; `kind` is None for entries with no dex entity,
    which are returned as-is. Falls back to the source text when the dex can't resolve it."""
    text = maybe_repair_cn(str(name or ""))
    if not text or not kind:
        return text
    disp = _dex_display(kind, text, lang)
    if disp:
        return disp
    for source, target in _REDECODE:
        try:
            candidate = text.encode(source).decode(target)
        except Exception:
            continue
        disp = _dex_display(kind, candidate, lang)
        if disp:
            return disp
    return text


def _flag_resolution(detail: dict[str, Any], name: str,
                     resolution: dict[str, Any] | None) -> dict[str, Any]:
    """Attach the typo-correction metadata to a COPY of the matched panel (the panel is shared lru-cache
    state — never mutate it). No-op when the query resolved exactly. Surfaces `query` (raw input),
    `resolved_name` (English canonical of the matched panel), and `name_resolution` (the dex fuzzy block)
    so a caller can distinguish an exact lookup from an auto-corrected typo."""
    if not resolution:
        return detail
    resolved = detail.get("pokemon_en") or detail.get("slug") or ""
    return {**detail, "query": name, "resolved_name": resolved,
            "name_resolution": {**resolution, "resolved": resolved}}


def _resolve_one(name: str, ranking: list[dict[str, Any]],
                 details_by_slug: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """Resolve one name against already-loaded ranking + details (no file I/O here). A fuzzy (typo) hit
    carries a non-silent `name_resolution` block on the returned copy; an exact hit returns the panel as-is."""
    aliases, resolution = dex_resolve(name)
    needles = {normalize(x) for x in aliases}
    needles.discard("")  # never match on empty fields
    for row in ranking:
        values = [
            row.get("slug", ""),
            row.get("pokemon", ""),
            row.get("alt_name", ""),
            row.get("pokemon_en", ""),
            row.get("pokemon_ja", ""),
        ]
        if any(normalize(v) in needles for v in values):
            return _flag_resolution(details_by_slug.get(row.get("slug")) or row, name, resolution)
    for row in details_by_slug.values():
        values = [row.get("slug", ""), row.get("pokemon", ""), row.get("pokemon_en", ""), row.get("pokemon_ja", "")]
        if any(normalize(v) in needles for v in values):
            return _flag_resolution(row, name, resolution)
    return None


def resolve_many(names: list[str], season: str, fmt: str) -> list[dict[str, Any] | None]:
    """Resolve several names against the season/format panels, loading the data files ONCE.
    Returns a list aligned to `names` (None where a name doesn't resolve)."""
    ranking = load_ranking(season, fmt)
    details_by_slug = {row.get("slug"): row for row in load_details(season, fmt)}
    return [_resolve_one(n, ranking, details_by_slug) for n in names]


def resolve_pokemon(name: str, season: str, fmt: str) -> dict[str, Any] | None:
    return resolve_many([name], season, fmt)[0]


# --- Canonical I/O contract (dev/conventions.md) ----------------------------------------
# Applied to every JSON CLI result via emit(): pokemon rows expose the join key `name` (English) plus
# localized `name_zh`/`name_ja` alongside the existing pokemon_*/slug (kept for back-compat), and move
# type/category are Title-cased to match dex/calc. Panel entries own `name` (the move/ability/item), so
# pokemon-identity keys are added ONLY to pure pokemon rows (slug present, no panel `key`) — never to
# the flattened search rows, where `name` is the matched entry. Data files are left untouched.
_ID_CANON = (("pokemon_en", "name"), ("pokemon", "name_zh"), ("pokemon_ja", "name_ja"))


def canonicalize(obj: Any) -> Any:
    if isinstance(obj, list):
        return [canonicalize(x) for x in obj]
    if isinstance(obj, dict):
        out = {k: (canonicalize(v) if isinstance(v, (dict, list)) else v) for k, v in obj.items()}
        if "slug" in out and "key" not in out:           # a pure pokemon row, not a panel/search row
            for src, dst in _ID_CANON:
                if out.get(src) and dst not in out:
                    out[dst] = out[src]
        for f in ("type", "category"):                   # match dex/calc Title-case
            if isinstance(out.get(f), str) and out[f]:
                out[f] = out[f].capitalize()
        return out
    return obj


def emit(data: Any, output: str) -> None:
    if output == "json":
        print(json.dumps(canonicalize(data), ensure_ascii=False, separators=(",", ":")))
    else:
        print(data if isinstance(data, str) else to_markdown(data))


def _md_pokemon(row: dict[str, Any]) -> str:
    lang = i18n.lang()
    direct = row.get({"en": "pokemon_en", "ja": "pokemon_ja"}.get(lang, "pokemon"))
    src = direct or row.get("pokemon") or row.get("pokemon_en") or row.get("slug") or ""
    return repair_display_name(src, "pokemon", lang)


def _md_panel_name(entry: dict[str, Any], panel: str) -> str:
    lang = i18n.lang()
    if panel == "spreads":
        return i18n.spread(entry)
    src = (entry.get("name_ja") if lang == "ja" else entry.get("name")) \
        or entry.get("name_ja") or entry.get("key") or ""
    return repair_display_name(src, _KIND_BY_PANEL.get(panel), i18n.lang())


def ranking_md(rows: list[dict[str, Any]]) -> str:
    lines = [f"| {i18n.t('rank')} | {i18n.t('pokemon')} | {i18n.t('slug')} | {i18n.t('en')} |", "|---:|---|---|---|"]
    for row in rows:
        lines.append(f"| {row.get('rank','')} | {_md_pokemon(row)} | {row.get('slug','')} | {row.get('pokemon_en','')} |")
    return "\n".join(lines)


def detail_md(detail: dict[str, Any], panel: str | None = None) -> str:
    heading_context = (f"{i18n.value('format', detail.get('format', ''))} · "
                       f"{detail.get('season')}/{detail.get('rule', '')}")
    lines = [
        f"# {_md_pokemon(detail)}{i18n.parens(heading_context)}",
        "",
        f"- {i18n.t('rank')}: {detail.get('rank','')}",
        f"- {i18n.t('slug')}: {detail.get('slug','')}",
        f"- {i18n.t('en')}: {detail.get('pokemon_en','')}",
    ]
    nr = detail.get("name_resolution")
    if nr:  # non-silent typo correction: tell the reader the query was auto-resolved
        correction = f"{i18n.t('fuzzy')}, {i18n.t('distance')} {nr.get('distance')}"
        lines.append(f"- {i18n.t('resolved')}: `{detail.get('query','')}` → {detail.get('resolved_name','')}"
                     f"{i18n.parens(correction)}")
    lines.append("")
    panels = detail.get("panels", {})
    selected = [norm_panel(panel)] if panel else ["moves", "items", "abilities", "natures", "partners", "spreads"]
    for key in selected:
        entries = panels.get(key, [])
        lines.extend([f"## {i18n.panel_label(key)}", "",
                      f"| {i18n.t('rank')} | {i18n.t('name')} | {i18n.t('usage')} | {i18n.t('extra')} |",
                      "|---:|---|---:|---|"])
        for entry in entries:
            extra = []
            for k in ("type", "category", "power", "accuracy"):
                if entry.get(k) not in ("", None):
                    value = i18n.value(k, entry.get(k)) if k in ("type", "category") else entry.get(k)
                    extra.append(f"{i18n.t(k) if k in ('type', 'category', 'power', 'accuracy') else k}={value}")
            lines.append(
                f"| {entry.get('rank','')} | {_md_panel_name(entry, key)} | "
                f"{percent_text(entry.get('percentage'))} | {i18n.list_sep().join(extra) if extra else '—'} |"
            )
        if not entries:
            lines.append("|  |  |  |  |")
        lines.append("")
    return "\n".join(lines)


def search_md(rows: list[dict[str, Any]]) -> str:
    lines = [f"| {i18n.t('pokemon_rank')} | {i18n.t('pokemon')} | {i18n.t('slug')} | {i18n.t('format')} | "
             f"{i18n.t('panel')} | {i18n.t('entry_rank')} | {i18n.t('name')} | {i18n.t('usage')} |",
             "|---:|---|---|---|---|---:|---|---:|"]
    for row in rows:
        lines.append(
            f"| {row.get('pokemon_rank','')} | {_md_pokemon(row)} | {row.get('slug','')} | {i18n.value('format', row.get('format',''))} | "
            f"{i18n.panel_label(row.get('panel',''))} | {row.get('entry_rank','')} | {_md_panel_name(row, row.get('panel',''))} | {percent_text(row.get('percentage'))} |"
        )
    return "\n".join(lines)


def to_markdown(data: Any) -> str:
    if isinstance(data, list):
        return search_md(data)
    if isinstance(data, dict):
        return detail_md(data)
    return str(data)


VALID_PANELS = {"moves", "items", "abilities", "natures", "partners", "spreads"}


def _emit_meta_error(query: str, code: str, message: str) -> None:
    """§3 error shape, always JSON — a machine parses stdout on a request-level failure."""
    emit({"ok": False, "query": query, "error": {"code": code, "message": message}}, "json")


def _require_data(season: str, fmt: str) -> None:
    """Guard: an unknown season/format (no cache file) is a bad REQUEST, not an empty metagame. Emit
    §3 `unknown_format` + exit 1 instead of silently returning rows:[] that a caller misreads as
    'nothing is used'. `both` passes if EITHER single or double exists."""
    fmts = ["single", "double"] if fmt == "both" else [fmt]
    if not any(ranking_path(season, f).exists() or details_path(season, f).exists() for f in fmts):
        _emit_meta_error(f"{season}/{fmt}", "unknown_format",
                         f"no metagame data for season={season} format={fmt} "
                         "(unknown season/format, or the cache is not built)")
        raise SystemExit(1)


def _require_panel(panel: str | None) -> None:
    """Guard: an unknown --panel would silently filter to []; make it a §3 `bad_input` instead."""
    if panel and norm_panel(panel) not in VALID_PANELS:
        _emit_meta_error(panel, "bad_input",
                         f"unknown panel '{panel}'; expected one of {sorted(VALID_PANELS)}")
        raise SystemExit(1)


def command_ranking(args: argparse.Namespace) -> None:
    args.season, args.rule = resolve_season_rule(args.season, args.rule)
    _require_data(args.season, args.format)
    rows = load_ranking(args.season, args.format)[: args.limit]
    emit({"season": args.season, "rule": args.rule, "format": args.format,
          "updated_at": load_ranking_document(args.season, args.format).get("updated_at"),
          "rows": rows} if args.output == "json" else ranking_md(rows), args.output)


def command_who_uses(args: argparse.Namespace) -> None:
    if not args.entry.strip() or args.limit < 0:
        _emit_meta_error(args.entry, "bad_input", "who-uses needs a nonempty entry and a nonnegative limit")
        raise SystemExit(1)
    season, rule = resolve_season_rule(args.season, args.rule)
    _require_data(season, args.format)
    panel = {"move": "moves", "item": "items", "ability": "abilities", "nature": "natures"}[args.kind]
    aliases, resolution = dex_alias_norms_rich(args.entry, (args.kind,))
    canonical = args.entry
    dex_found = None
    c = _dex_conn()
    if c is not None:
        rr = _dex.resolve_name(c, args.kind, args.entry)
        dex_found = bool(rr.get("canonical"))
        canonical = rr.get("canonical") or args.entry
    rows = iter_panel_rows(season, args.format, panel)
    english = {r.get("slug"): r.get("pokemon_en") for r in load_ranking(season, args.format)}
    for row in rows:
        row["pokemon_en"] = english.get(row.get("slug"))
    out = meta_views.who_uses(rows, aliases, limit=args.limit)
    if dex_found is False and not out["matched"]:
        emit({"ok": False, "query": args.entry, "error": {"code": "not_found",
              "message": f"no {args.kind} matches this name in the battle dex or meta panel"}}, "json")
        return
    out.update({"entry": canonical, "kind": args.kind, "format": args.format,
                "season": season, "rule": rule,
                "updated_at": load_json(details_path(season, args.format), {}).get("updated_at")})
    if resolution:
        out["query"] = args.entry
        out["name_resolution"] = resolution
    emit(out, "json")


def _view_file(kind: str, season: str, rule: str, fmt: str) -> dict[str, Any] | None:
    path = CACHE_DIR / f"{kind}_{season}_{fmt}.json"
    if not path.is_file():
        return None
    doc = load_json(path, {})
    try:
        meta_views.require_identity(doc, season, rule, fmt)
    except ValueError as exc:
        _emit_meta_error(str(path.name), "authority_mismatch", str(exc))
        raise SystemExit(1) from exc
    return doc


def _rank_trend(args: argparse.Namespace) -> tuple[str, str, dict[str, Any]]:
    season, rule = resolve_season_rule(args.season, args.rule)
    doc = _view_file("trend", season, rule, args.format)
    if doc is None:
        _emit_meta_error(f"{season}/{args.format}", "not_found", "no stored rank trend for this season/format")
        raise SystemExit(0)
    return season, rule, doc


def command_trend(args: argparse.Namespace) -> None:
    season, rule, doc = _rank_trend(args)
    requested = args.pokemon
    name = requested
    resolution = None
    form_note = None
    c = _dex_conn()
    if c is not None:
        rr = _dex.resolve_name(c, "pokemon", requested)
        if rr.get("canonical"):
            name = rr["canonical"]
            if rr.get("is_mega") and rr.get("base_species"):
                form_note = f"{name} is tracked under base species {rr['base_species']}"
                name = rr["base_species"]
            if rr.get("match_type") == "fuzzy":
                resolution = {"match_type": "fuzzy", "score": rr.get("score"),
                              "distance": rr.get("distance"), "from": normalize(requested)}
    names = doc.get("names") or {}
    slug = next((s for s, labels in names.items() if normalize(labels.get("en") or "") == normalize(name)), None)
    if slug is None:
        slug = next((s for s, labels in names.items() if any(normalize(v) == normalize(name)
                     for v in labels.values())), None)
    if slug is None and name in (doc.get("ranks") or {}):
        slug = name
    if slug is None:
        emit({"ok": False, "query": requested, "error": {"code": "not_found",
              "message": "Pokemon is not tracked by this season's rank trend"}}, "json")
        return
    usage = _view_file("usage_trend", season, rule, args.format)
    try:
        out = meta_views.trend(doc, usage, slug, (names.get(slug) or {}).get("en") or name)
    except ValueError as exc:
        _emit_meta_error(requested, "authority_mismatch", str(exc))
        raise SystemExit(1) from exc
    for panel, rows in out.get("usage_shifts", {}).items():
        for row in rows:
            source_name = row["name"]
            row["name"] = _dex_display(_KIND_BY_PANEL[panel], source_name, "en") or source_name
            if row["name"] == source_name:
                row["source_name"] = source_name
    if form_note:
        out["form_note"] = form_note
    if resolution:
        out.update({"query": requested, "resolved_name": rr["canonical"], "name_resolution": resolution})
    state = current_state()
    seasons = list(state.get("seasons") or {})
    if season in seasons and seasons.index(season) > 0:
        previous = seasons[seasons.index(season) - 1]
        if ranking_path(previous, args.format).is_file():
            prior = next((r for r in load_ranking(previous, args.format) if r.get("slug") == slug), None)
            out["previous_season"] = {"season": previous,
                                      "rule": state["seasons"][previous].get("rule"),
                                      "final_rank": prior.get("rank") if prior else None}
    emit(out, "json")


def command_movers(args: argparse.Namespace) -> None:
    if args.limit < 0:
        _emit_meta_error(str(args.limit), "bad_input", "movers limit must be nonnegative")
        raise SystemExit(1)
    season, rule, doc = _rank_trend(args)
    report = _view_file("report", season, rule, args.format)
    try:
        out = meta_views.movers(doc, report, limit=args.limit)
    except ValueError as exc:
        _emit_meta_error(f"{season}/{args.format}", "authority_mismatch", str(exc))
        raise SystemExit(1) from exc
    emit(out, "json")


def _panel_filtered(detail: dict[str, Any], panel: str | None) -> dict[str, Any]:
    if not panel:
        return detail
    return {**detail, "panels": {norm_panel(panel): detail.get("panels", {}).get(norm_panel(panel), [])}}


def command_detail(args: argparse.Namespace) -> None:
    args.season, args.rule = resolve_season_rule(args.season, args.rule)
    _require_data(args.season, args.format)
    _require_panel(args.panel)
    # De-dup while preserving order: `detail Garchomp --pokemon Garchomp` (positional + flag naming the
    # same mon) must not resolve/print it twice (audit 2026-07-06).
    names = list(dict.fromkeys(list(args.pokemon or []) + list(getattr(args, "pokemon_pos", None) or [])))
    if not names:
        args.parser.error("detail requires --pokemon <name ...> or positional <name ...>")
    resolved = resolve_many(names, args.season, args.format)
    if len(names) == 1:
        # Single name keeps the original scalar shape (object for json, md report).
        detail = resolved[0]
        if not detail:
            # A not-found Pokemon in a VALID season is a graceful miss, not a failure -> exit 0 (§3),
            # consistent with the batch path below. The error `message` stays English-stable (machine
            # contract, paired with the stable `code`); md prints the localized prose to stdout.
            if args.output == "json":
                msg = f"not found: {names[0]} in {args.season} {args.format}"
                emit({"ok": False, "query": names[0], "error": {"code": "not_found", "message": msg}}, "json")
            else:
                print(i18n.t("not_found", query=names[0], context=f"{args.season} {args.format}"))
            return
        emit(_panel_filtered(detail, args.panel) if args.output == "json" else detail_md(detail, args.panel),
             args.output)
        return
    # Batch: resolve every name in ONE invocation (data files loaded once). Aligned to `names`;
    # an unresolved name becomes the uniform error object rather than aborting the whole batch.
    if args.output == "json":
        # Batch errors carry `index` to align with request order (conventions.md error shape; audit
        # 2026-06-24 — only `query` was present before).
        out = [_panel_filtered(d, args.panel) if d
               else {"ok": False, "index": i, "query": n,
                     "error": {"code": "not_found", "message": f"not found: {n} in {args.season} {args.format}"}}
               for i, (n, d) in enumerate(zip(names, resolved))]
        emit(out, "json")
    else:
        blocks = [detail_md(d, args.panel) if d else f"# {n}\n- {i18n.t('nf')}" for n, d in zip(names, resolved)]
        print("\n\n---\n\n".join(blocks))


INFERENCE_PRIOR_PANELS = {"natures": "nature", "items": "item", "abilities": "ability"}


def _inference_prior_panel(rows: list[dict[str, Any]], kind: str, connection: Any) -> list[dict[str, Any]]:
    """Keep the web inference candidate cut, retaining unnormalized source percentages."""
    if not isinstance(rows, list):
        raise ValueError(f"invalid {kind} panel: expected a list")
    out = []
    for row in rows[:10]:
        if not isinstance(row, dict):
            raise ValueError(f"invalid {kind} panel entry: expected an object")
        percentage = row.get("percentage")
        if percentage is None:
            continue
        if (isinstance(percentage, bool) or not isinstance(percentage, (int, float))
                or not math.isfinite(percentage) or not 0 <= percentage <= 100):
            raise ValueError(f"invalid {kind} panel percentage: {percentage!r}")
        if percentage < 1:
            continue
        name = row.get("name") or row.get("name_ja")
        resolved = _dex.resolve_name(connection, kind, name, fuzzy=False) if isinstance(name, str) else {}
        canonical = resolved.get("canonical")
        if not canonical:
            raise ValueError(f"cannot canonicalize {kind} panel entry: {name!r}")
        out.append({"name": canonical, "percentage": percentage,
                    "rank": row.get("rank")})
    return out


def command_inference_prior(args: argparse.Namespace) -> None:
    season, rule = resolve_season_rule(args.season, args.rule)
    source = details_path(season, args.format)
    if not source.exists():
        _emit_meta_error(f"{season}/{args.format}", "unknown_format", "detail snapshot is unavailable")
        raise SystemExit(1)
    connection = _dex_conn()
    if connection is None:
        _emit_meta_error(args.pokemon, "engine_unavailable", "sibling dex is required for canonical priors")
        raise SystemExit(1)
    requested = _dex.resolve_name(connection, "pokemon", args.pokemon)
    if not requested.get("canonical"):
        _emit_meta_error(args.pokemon, (requested.get("error") or {}).get("code", "not_found"),
                         (requested.get("error") or {}).get("message", "Pokemon not found in battle dex"))
        return
    base = requested.get("base_species") if requested.get("is_mega") else requested["canonical"]
    detail = resolve_pokemon(base, season, args.format)
    if not detail:
        _emit_meta_error(args.pokemon, "not_found", f"no in-game detail for {base} in {season} {args.format}")
        return
    document = load_json(source, {})
    if (not isinstance(document, dict) or any(document.get(key) != value for key, value in
                                                  (("season", season), ("rule", rule), ("format", args.format)))
            or any(detail.get(key) != value for key, value in
                   (("season", season), ("rule", rule), ("format", args.format)))
            or not isinstance(detail.get("panels"), dict)):
        _emit_meta_error(args.pokemon, "authority_mismatch", "detail snapshot identity or panels are invalid")
        raise SystemExit(1)
    try:
        panels = {panel: _inference_prior_panel(detail["panels"].get(panel, []), kind, connection)
                  for panel, kind in INFERENCE_PRIOR_PANELS.items()}
    except ValueError as exc:
        _emit_meta_error(args.pokemon, "authority_mismatch", str(exc))
        raise SystemExit(1) from exc
    result = {"schema": "inference_prior.v1", "pokemon": requested["canonical"],
              "base_species": base, "season": season, "rule": rule, "format": args.format,
              "updated_at": document.get("updated_at"),
              "source": "in_game_species_detail", "panel_limit": 10, "min_percentage": 1,
              "panels": panels}
    if requested.get("match_type") == "fuzzy":
        result["name_resolution"] = {"query": args.pokemon, "canonical": requested["canonical"],
                                     "match_type": "fuzzy", "score": requested.get("score"),
                                     "distance": requested.get("distance")}
    emit(result, "json")


# --- KO axis --------------------------------------------------------------------------------
# A second data family (ko_<season>_<format>.json) with its own upstream and snapshot clock. Its
# object panels are SPECIES-level (keyed by national dex no) and carry no percentage — the source
# publishes an ordering only — while the move panels are a reserved tier that stays `null` until
# collected. Both facts are restated in every answer's `coverage`, never left to be inferred.
KO_OBJECT_PANELS = ("ko_targets", "koed_by")
KO_MOVE_PANELS = ("ko_moves", "koed_by_moves")
VALID_KO_PANELS = {*KO_OBJECT_PANELS, *KO_MOVE_PANELS}
# Accepted --panel spellings, including the source-facing words a caller is likely to reach for.
_KO_PANEL_ALIASES = {
    "beats": "ko_targets", "ko": "ko_targets", "kos": "ko_targets", "targets": "ko_targets",
    "ko_targets": "ko_targets",
    "counters": "koed_by", "koed": "koed_by", "koed_by": "koed_by",
    "ko_moves": "ko_moves", "komoves": "ko_moves",
    "koed_by_moves": "koed_by_moves", "koedbymoves": "koed_by_moves",
}


def norm_ko_panel(panel: str) -> str:
    return _KO_PANEL_ALIASES.get(str(panel).strip().lower().replace("-", "_"), str(panel))


def _ko_entry_name(entry: dict[str, Any], panel: str) -> str:
    """Display for one KO entry in the active language.

    Object entries carry all three names inline — they are keyed by a dex NUMBER, which the dex
    resolver cannot localize on its own — so the fallback chain ends at `name_en` rather than
    borrowing a form name. Move entries localize through the dex like any other move panel."""
    if panel in KO_MOVE_PANELS:
        return _md_panel_name(entry, "moves")
    order = {"zh": ("name", "name_en", "name_ja"),
             "ja": ("name_ja", "name_en", "name"),
             "en": ("name_en", "name", "name_ja")}[i18n.lang()]
    for key in order:
        if entry.get(key):
            return str(entry[key])
    return str(entry.get("key") or "")


def _ko_row_for(name: str, season: str, fmt: str) -> dict[str, Any] | None:
    """Resolve a query to one KO row, reusing the dex alias set the other commands use."""
    aliases, resolution = dex_resolve(name)
    needles = {normalize(x) for x in aliases}
    needles.discard("")
    for row in load_ko(season, fmt).get("rows") or []:
        values = [row.get("slug", ""), row.get("pokemon", ""), row.get("pokemon_en", ""),
                  row.get("pokemon_ja", "")]
        if any(normalize(v) in needles for v in values):
            return _flag_resolution(row, name, resolution)
    return None


def ko_md(row: dict[str, Any], meta: dict[str, Any], panel: str | None) -> str:
    coverage = meta.get("coverage") or {}
    heading = (f"{i18n.value('format', meta.get('format', ''))} · "
               f"{meta.get('season')}/{meta.get('rule', '')}")
    lines = [f"# {_md_pokemon(row)}{i18n.parens(heading)}", "",
             f"- {i18n.t('rank')}: {row.get('rank', '')}",
             f"- {i18n.t('ko_snapshot')}: {meta.get('updated_at', '')}",
             f"- {i18n.t('ko_no_pct')}",
             f"- {i18n.t('ko_species_level')}"]
    if row.get("name_resolution"):
        lines.append(f"- {i18n.t('resolved')}: `{row.get('query')}` → {row.get('resolved_name')}")
    if coverage.get("reused_from"):
        lines.append(f"- {i18n.t('ko_reused_from', season=coverage['reused_from']['season'])}")
    if coverage.get("move_share") == "absent":
        lines.append(f"- {i18n.t('ko_moves_absent')}")
    lines.append("")
    panels = row.get("panels") or {}
    for key in ([panel] if panel else [*KO_OBJECT_PANELS, *KO_MOVE_PANELS]):
        entries = panels.get(key)
        lines.append(f"## {i18n.panel_label(key)}")
        retained = (row.get("panel_reused_from") or {}).get(key)
        if retained:
            lines.append(i18n.t("ko_zero_retained", season=retained["season"],
                                time=retained["updated_at"]))
        if entries is None:                      # tier not collected — never rendered as "none"
            lines.extend([i18n.t("ko_moves_absent"), ""])
            continue
        if not entries:
            lines.extend([i18n.t("nf"), ""])
            continue
        for entry in entries:
            usage = percent_text(entry.get("percentage"))
            suffix = f" ({usage})" if usage else ""
            # A repeated species in one list is an acknowledged upstream ambiguity, not a duplicated
            # row — say so inline, or the reader reads it as a bug (see `form_collapsed`).
            if entry.get("form_collapsed"):
                suffix += i18n.parens(i18n.t("ko_form_collapsed"))
            lines.append(f"{ranked_prefix(entry)}{_ko_entry_name(entry, key)}{suffix}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def command_ko(args: argparse.Namespace) -> None:
    args.season, args.rule = resolve_season_rule(args.season, args.rule)
    _require_data(args.season, args.format)
    panel = norm_ko_panel(args.panel) if args.panel else None
    if panel and panel not in VALID_KO_PANELS:
        _emit_meta_error(args.panel, "bad_input",
                         f"unknown KO panel '{args.panel}'; expected one of {sorted(VALID_KO_PANELS)}")
        raise SystemExit(1)
    meta = load_ko(args.season, args.format)
    context = f"{args.season} {args.format}"
    if not meta.get("rows"):
        # The season/format is valid but this axis was not collected for it — a DATA GAP, not a bad
        # request. So it is a graceful miss (exit 0) that NAMES the gap, instead of an empty list a
        # caller could read as "this Pokemon knocks nothing out".
        if args.output == "json":
            emit({"ok": False, "query": context, "error": {
                "code": "not_found",
                "message": f"no KO data for {context} (this snapshot was not collected)"}}, "json")
        else:
            print(i18n.t("ko_missing", context=context))
        return
    names = list(dict.fromkeys(list(args.pokemon or [])
                               + list(getattr(args, "pokemon_pos", None) or [])))
    header = {"season": args.season, "rule": args.rule, "format": args.format,
              "updated_at": meta.get("updated_at"), "coverage": meta.get("coverage")}
    if not names:
        # No name asked: answer with coverage. This is what a caller reads BEFORE spending a lookup
        # on a panel that may not be collected in this snapshot.
        if args.output == "json":
            emit({**header, "rows": len(meta.get("rows") or [])}, "json")
            return
        absent = (meta.get("coverage") or {}).get("move_share") == "absent"
        print("\n".join([
            f"# {i18n.t('ko_snapshot')}: {meta.get('updated_at', '')}",
            f"- {i18n.t('format')}: {i18n.value('format', args.format)}",
            f"- {i18n.t('pokemon')}: {len(meta.get('rows') or [])}",
            f"- {i18n.t('ko_no_pct')}",
            f"- {i18n.t('ko_species_level')}",
            *([f"- {i18n.t('ko_reused_from', season=meta['coverage']['reused_from']['season'])}"]
              if (meta.get("coverage") or {}).get("reused_from") else []),
            *([f"- {i18n.t('ko_moves_absent')}"] if absent else []),
        ]))
        return
    resolved = [(n, _ko_row_for(n, args.season, args.format)) for n in names]

    def _shape(row: dict[str, Any]) -> dict[str, Any]:
        if not panel:
            return row
        return {**row, "panels": {panel: (row.get("panels") or {}).get(panel)}}

    def _miss(name: str, index: int | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "query": name, "error": {
            "code": "not_found", "message": f"not found: {name} in {context}"}}
        if index is not None:
            out = {"ok": False, "index": index, **{k: v for k, v in out.items() if k != "ok"}}
        return out

    if len(names) == 1:
        name, row = resolved[0]
        if not row:
            if args.output == "json":
                emit(_miss(name), "json")
            else:
                print(i18n.t("not_found", query=name, context=context))
            return
        emit({**header, **_shape(row)} if args.output == "json" else ko_md(row, meta, panel),
             args.output)
        return
    if args.output == "json":
        emit([{**header, **_shape(row)} if row else _miss(name, i)
              for i, (name, row) in enumerate(resolved)], "json")
        return
    print("\n\n---\n\n".join(ko_md(row, meta, panel) if row else f"# {name}\n- {i18n.t('nf')}"
                            for name, row in resolved))


def command_ko_insights(args: argparse.Namespace) -> None:
    """Bidirectional KO x usage exposure relations & lethal move profile (`observed_ko_relation.v1`)."""
    import ko_insights as _ki
    args.season, args.rule = resolve_season_rule(args.season, args.rule)
    _require_data(args.season, args.format)
    meta = load_ko(args.season, args.format)
    context = f"{args.season} {args.format}"
    if not meta.get("rows"):
        emit({"ok": False, "query": context, "error": {
            "code": "not_found",
            "message": f"no KO data for {context} (this snapshot was not collected)"}}, "json")
        return
    names = list(args.pokemon or []) + list(getattr(args, "pokemon_pos", None) or [])
    if not names:
        _emit_meta_error("ko-insights", "bad_input", "ko-insights requires at least one --pokemon name")
        raise SystemExit(1)
    ranking_doc = load_ranking_document(args.season, args.format)
    ranking_rows = ranking_doc.get("rows") or []
    usage_rank = {
        str(r.get("pokemon_en") or r.get("name")): int(r["rank"])
        for r in ranking_rows
        if (r.get("pokemon_en") or r.get("name")) and isinstance(r.get("rank"), int)
    }
    ko_idx = _ki.build_ko_index(meta, usage_rank)
    resolved = [(n, _ko_row_for(n, args.season, args.format)) for n in names]
    timestamps = {
        "ko_updated_at": meta.get("updated_at"),
        "ranking_updated_at": ranking_doc.get("updated_at"),
    }

    def _enrich(row: dict[str, Any]) -> dict[str, Any]:
        out = {**timestamps, **_ki.analyze_species_ko(meta, row, usage_rank, ko_index=ko_idx)}
        for k in ("name_resolution", "query", "resolved_name"):
            if k in row:
                out[k] = row[k]
        return out

    if len(names) == 1:
        name, row = resolved[0]
        if not row:
            emit({"ok": False, "query": name, "error": {
                "code": "not_found", "message": f"not found: {name} in {context}"}}, "json")
            return
        emit(_enrich(row), "json")
        return
    out_list = []
    for i, (name, row) in enumerate(resolved):
        if row:
            out_list.append(_enrich(row))
        else:
            out_list.append({"ok": False, "index": i, "query": name, "error": {
                "code": "not_found", "message": f"not found: {name} in {context}"}})
    emit(out_list, "json")


def iter_panel_rows(season: str, fmt: str, panel: str | None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    panels = [norm_panel(panel)] if panel else ["moves", "items", "abilities", "natures", "partners", "spreads"]
    for detail in load_details(season, fmt):
        for key in panels:
            for entry in detail.get("panels", {}).get(key, []) or []:
                row = {
                    "pokemon_rank": detail.get("rank"),
                    "pokemon": detail.get("pokemon"),
                    "slug": detail.get("slug"),
                    "format": fmt,
                    "season": season,
                    "rule": detail.get("rule", ""),
                    "panel": key,
                    "entry_rank": entry.get("rank"),
                    "name": entry.get("name"),
                    "name_ja": entry.get("name_ja"),
                    "percentage": entry.get("percentage"),
                }
                row.update({k: v for k, v in entry.items() if k not in row})
                rows.append(row)
    return rows


def percent_text(value: Any) -> str:
    if value in ("", None):
        return ""
    try:
        return f"{float(value):g}%"
    except Exception:
        return str(value)


def ranked_prefix(entry: dict[str, Any]) -> str:
    rank = entry.get("rank")
    return f"{rank}. " if rank not in ("", None) else ""


_REPORT_TABLES = [("rank_moves", "名次显著变动 / rank moves"), ("new_entries", "新进榜 / new entries"),
                  ("dropped", "掉榜 / dropped"), ("config_changes", "配置显著变动 / config changes")]


def _report_md(season: str, rule: str, reports: dict[str, Any], missing: list[str]) -> str:
    lines = [f"# {season} / {rule} — {i18n.t('report_update')}"]
    for fmt, rep in reports.items():
        lines.append(f"\n## {fmt}  ({i18n.t('report_generated')} {rep.get('generated_at', '?')})")
        for key, label in _REPORT_TABLES:
            lines.append(f"- {label}: {len(rep.get(key) or [])}")
    if missing:
        lines.append(f"\n_{i18n.t('report_missing', fmts=', '.join(missing))}_")
    return "\n".join(lines)


def command_report(args: argparse.Namespace) -> None:
    """Emit the factual update report (`report_<season>_<fmt>.json`) through the CLI — the canonical way
    to read it, so a caller never hand-builds the internal data path. Facts only (significant ranking /
    config change tables vs the previous snapshot); JSON is the source of truth, md is a count summary."""
    args.season, args.rule = resolve_season_rule(args.season, args.rule)
    fmts = ["single", "double"] if args.format == "both" else [args.format]
    reports: dict[str, Any] = {}
    missing: list[str] = []
    for fmt in fmts:
        p = CACHE_DIR / f"report_{args.season}_{fmt}.json"
        if p.exists():
            reports[fmt] = json.loads(p.read_text(encoding="utf-8"))
        else:
            missing.append(fmt)
    if not reports:
        # A report may legitimately not exist yet (never refreshed) — a graceful miss (§3), exit 0.
        _emit_meta_error(f"{args.season}/{args.format}", "not_found",
                         f"no update report for season={args.season} format={args.format}")
        raise SystemExit(0)
    if args.output == "json":
        out = {"season": args.season, "rule": args.rule, "format": args.format, "reports": reports}
        if missing:
            out["missing"] = missing
        emit(out, "json")
    else:
        print(_report_md(args.season, args.rule, reports, missing))


class _MetaWhereError(Exception):
    """A malformed boolean `--where` query (bad node/field/expr) -> §3 bad_input."""


def _meta_hay(row: dict[str, Any]) -> str:
    return normalize(" ".join(str(row.get(k, "")) for k in ("name", "name_ja", "key", "slug", "pokemon")))


def _meta_num_cmp(raw: Any, expr: Any) -> bool:
    """Compare a row's numeric field (percentage / rank) to `expr` like `>=10`, `<40`, `2`. A missing
    field never satisfies a numeric test. A bad expr raises _MetaWhereError (eager-validated with raw=None)."""
    m = re.match(r"^\s*(>=|<=|==|=|>|<)?\s*(-?\d+(?:\.\d+)?)\s*$", str(expr))
    if not m:
        raise _MetaWhereError(f"bad numeric expression: {expr!r} (use e.g. >=10 or a bare number)")
    if raw in (None, ""):
        return False
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return False
    o, t = m.group(1) or "==", float(m.group(2))
    return {">=": v >= t, "<=": v <= t, ">": v > t, "<": v < t, "==": v == t, "=": v == t}[o]


def _meta_leaf(field: str, value: Any, name_kinds):
    """Per-row predicate for ONE meta search leaf. Returns (pred(row)->bool, unresolved:dict|None).
    name/pokemon resolve through the dex alias sets ONCE (cross-language); type via dex canonical;
    usage/rank/entry_rank are numeric exprs on the panel row's percentage / ranks; panel/category exact."""
    f = str(field).lower()
    if f == "name":
        aset, _res = dex_alias_norms_rich(str(value), name_kinds)
        return ((lambda row: any(a in _meta_hay(row) for a in aset)) if aset else (lambda row: False),
                None if aset else {"field": "name", "value": str(value)})
    if f in {"pokemon", "mon"}:
        aset, _res = dex_alias_norms_rich(str(value), ("pokemon",))
        return ((lambda row: any(a in normalize(str(row.get("pokemon", ""))) for a in aset)) if aset
                else (lambda row: False), None if aset else {"field": "pokemon", "value": str(value)})
    if f == "type":
        wanted = dex_canonical_type(str(value))
        wn = normalize(wanted or str(value))
        return (lambda row: normalize(str(row.get("type", ""))) == wn), (None if wanted else {"field": "type", "value": str(value)})
    if f in {"category", "cat"}:
        cv = normalize(str(value))
        return (lambda row: normalize(str(row.get("category", ""))) == cv), None
    if f in {"usage", "percentage"}:
        _meta_num_cmp(None, value)
        return (lambda row: _meta_num_cmp(row.get("percentage"), value)), None
    if f in {"rank", "pokemon_rank"}:
        _meta_num_cmp(None, value)
        return (lambda row: _meta_num_cmp(row.get("pokemon_rank"), value)), None
    if f == "entry_rank":
        _meta_num_cmp(None, value)
        return (lambda row: _meta_num_cmp(row.get("entry_rank"), value)), None
    if f == "panel":
        pv = normalize(str(value))
        return (lambda row: normalize(str(row.get("panel", ""))) == pv), None
    raise _MetaWhereError(f"unknown condition field: {field}; expected "
                          "name/pokemon/type/category/usage/rank/entry_rank/panel")


def _compile_meta_where(node: Any, name_kinds, sink: dict[str, Any]):
    """Compile a boolean query AST into a per-row predicate (same grammar as dex `--where`): a node is a
    SINGLE-key object {and|or:[...]} / {not:node} / a leaf {<field>:<value>}. Unresolved leaves accumulate
    in `sink`."""
    if not isinstance(node, dict) or len(node) != 1:
        raise _MetaWhereError('each query node must be a single-key object: {"and"|"or":[...]}, '
                              '{"not":{...}}, or a leaf {"<field>":<value>}')
    (key, val), = node.items()
    k = str(key).lower()
    if k in {"and", "or"}:
        if not isinstance(val, list) or not val:
            raise _MetaWhereError(f'"{k}" takes a non-empty list of sub-queries')
        preds = [_compile_meta_where(ch, name_kinds, sink) for ch in val]
        return (lambda row: all(p(row) for p in preds)) if k == "and" else (lambda row: any(p(row) for p in preds))
    if k == "not":
        sub = _compile_meta_where(val, name_kinds, sink)
        return lambda row: not sub(row)
    pred, unres = _meta_leaf(key, val, name_kinds)
    if unres:
        sink["unresolved"].append(unres)
    return pred


def _meta_where_rows(args: argparse.Namespace, formats: list[str]) -> list[dict[str, Any]]:
    """The boolean `--where` path of `search`: compile the AST once, scan panel rows, return matches.
    A malformed query emits the §3 bad_input shape and exits; unresolved leaves surface on stderr
    (meta search's JSON is a bare row list, same channel as its name-correction signals)."""
    try:
        ast = json.loads(sys.stdin.read() if args.where == "-" else args.where)
    except json.JSONDecodeError as e:
        _emit_meta_error(args.where, "bad_input", f"--where must be valid JSON: {e}")
        raise SystemExit(1)
    if args.panel:
        p = norm_panel(args.panel)
        name_kinds = (_KIND_BY_PANEL[p],) if p in _KIND_BY_PANEL else ()
    else:
        name_kinds = ("move", "item", "ability", "pokemon", "nature")
    sink: dict[str, Any] = {"unresolved": []}
    try:
        pred = _compile_meta_where(ast, name_kinds, sink)
    except _MetaWhereError as e:
        _emit_meta_error(args.where, "bad_input", str(e))
        raise SystemExit(1)
    rows = [row for fmt in formats for row in iter_panel_rows(args.season, fmt, args.panel) if pred(row)]
    for u in sink["unresolved"]:
        print(f"unresolved where leaf: {u['field']}={u['value']} (filtered literally; 0 here = the keyword, not the data)",
              file=sys.stderr)
    return rows


def command_search(args: argparse.Namespace) -> None:
    args.season, args.rule = resolve_season_rule(args.season, args.rule)
    _require_data(args.season, args.format)
    _require_panel(args.panel)
    formats = ["single", "double"] if args.format == "both" else [args.format]
    results: list[dict[str, Any]] = []
    if args.where is not None:
        # Boolean AND/OR/NOT query path (the AND-only --name/--type/--category/--min-usage shorthand
        # cannot express OR/NOT). Same sort/limit/emit tail as the shorthand below.
        results = _meta_where_rows(args, formats)
        results.sort(key=lambda r: (r.get("format", ""), r.get("pokemon_rank") or 9999, r.get("panel", ""), r.get("entry_rank") or 9999))
        results = results[: args.limit]
        emit(results if args.output == "json" else search_md(results), args.output)
        return
    # Resolve --name through the dex so an English/Chinese/JP query matches a panel row stored in another
    # language (the move/item/ability panels carry no English). The kinds searched come from --panel; a
    # bare search (no panel) covers every entity panel. Each needle expands to its cross-language alias
    # set and matches if ANY alias is present — done once per query, not per row.
    if args.panel:
        p = norm_panel(args.panel)
        name_kinds = (_KIND_BY_PANEL[p],) if p in _KIND_BY_PANEL else ()
    else:
        name_kinds = ("move", "item", "ability", "pokemon", "nature")
    name_alias_sets = []
    for x in args.name:
        aset, resolution = dex_alias_norms_rich(x, name_kinds)
        name_alias_sets.append(aset)
        if resolution:
            # A fuzzy (typo) --name is auto-corrected; keep it NON-SILENT so the caller doesn't read the
            # rows as an exact-query result. search's JSON is a deliberate bare list (no envelope to hold
            # a resolution block), and one query fans out to many rows, so the correction is surfaced on
            # stderr — the same channel the team skill uses for name corrections (_emit_name_flags) — not
            # embedded per-row. The matched rows still carry the canonical name/name_ja themselves.
            print(i18n.t("search_name_corrected", frm=x, to=resolution["resolved"],
                         distance=resolution.get("distance"), score=resolution.get("score")),
                  file=sys.stderr)
    wanted_type = dex_canonical_type(args.type) if args.type else None
    for fmt in formats:
        for row in iter_panel_rows(args.season, fmt, args.panel):
            hay = normalize(" ".join(str(row.get(k, "")) for k in ("name", "name_ja", "key", "slug", "pokemon")))
            if name_alias_sets and not all(any(a in hay for a in aset) for aset in name_alias_sets):
                continue
            if wanted_type and normalize(row.get("type", "")) != normalize(wanted_type):
                continue
            if args.category and normalize(row.get("category", "")) != normalize(args.category):
                continue
            if args.min_usage is not None:
                try:
                    if float(row.get("percentage") or 0) < args.min_usage:
                        continue
                except Exception:
                    continue
            results.append(row)
    results.sort(key=lambda r: (r.get("format", ""), r.get("pokemon_rank") or 9999, r.get("panel", ""), r.get("entry_rank") or 9999))
    results = results[: args.limit]
    # JSON output is a bare list of matched panel rows (consistent with `detail`); the season/rule are
    # query inputs the caller already knows, and each row carries its own format/panel/identity.
    emit(results if args.output == "json" else search_md(results), args.output)


def command_compare(args: argparse.Namespace) -> None:
    args.season, args.rule = resolve_season_rule(args.season, args.rule)
    rows = []
    resolution = None        # captured from whichever format resolves (same query for both)
    resolved_name = None
    for fmt in ("single", "double"):
        detail = resolve_pokemon(args.pokemon, args.season, fmt)
        if not detail:
            rows.append({"format": fmt, "found": False})
            continue
        if detail.get("name_resolution") and resolution is None:
            resolution = detail["name_resolution"]
            resolved_name = detail.get("resolved_name")
        panels = detail.get("panels", {})
        rows.append(
            {
                "format": fmt,
                "found": True,
                "rank": detail.get("rank"),
                "pokemon": detail.get("pokemon"),
                # Thread the English/JP identity so canonicalize emits `name` — the cross-skill JOIN key
                # (every skill must carry it). Without pokemon_en the row had only pokemon/slug, so `name`
                # vanished and a caller couldn't feed compare output to calc/dex (audit 2026-06-28).
                "pokemon_en": detail.get("pokemon_en"),
                "pokemon_ja": detail.get("pokemon_ja"),
                "slug": detail.get("slug"),
                "top_moves": [x.get("name") for x in panels.get("moves", [])[:5]],
                "top_items": [x.get("name") for x in panels.get("items", [])[:5]],
                "top_abilities": [x.get("name") for x in panels.get("abilities", [])[:3]],
                "top_partners": [x.get("name") for x in panels.get("partners", [])[:5]],
                "updated_at": load_json(details_path(args.season, fmt), {}).get("updated_at"),
                "panel_shares": {p: [{"name": repair_display_name(x.get("name") or x.get("name_ja"),
                                                                  _KIND_BY_PANEL[p], "en"),
                                       "percentage": x.get("percentage"), "rank": x.get("rank")}
                                      for x in panels.get(p, [])[:5]]
                                 for p in ("moves", "items", "abilities", "natures", "partners")},
            }
        )
    if args.output == "json":
        # Key the per-format results by format ("single"/"double") so callers can address them
        # directly (compared["single"]); season/rule/pokemon stay as sibling metadata.
        out = {"season": args.season, "rule": args.rule, "pokemon": args.pokemon}
        if resolution:  # non-silent typo correction
            out["resolved_name"] = resolved_name
            out["name_resolution"] = resolution
        for row in rows:
            out[row["format"]] = row
        emit(out, args.output)
        return
    lines = [f"# {i18n.t('pokemon')}: {repair_display_name(args.pokemon, 'pokemon', i18n.lang())}", ""]
    if resolution:
        correction = f"{i18n.t('fuzzy')}, {i18n.t('distance')} {resolution.get('distance')}"
        lines.append(f"- {i18n.t('resolved')}: `{args.pokemon}` → {resolved_name}{i18n.parens(correction)}")
        lines.append("")
    for row in rows:
        if not row.get("found"):
            lines.append(f"## {row['format']}\n{i18n.t('nf')}\n")
            continue
        lines.append(f"## {i18n.value('format', row['format'])}")
        lines.append(f"- {i18n.t('rank')}: {row.get('rank')}")
        lines.append(f"- {i18n.t('pokemon')}: {_md_pokemon(row)}{i18n.parens(row.get('slug'))}")
        for panel in ("moves", "items", "abilities", "natures", "partners"):
            values = [f"{repair_display_name(x['name'], _KIND_BY_PANEL.get(panel), i18n.lang())}"
                      f" ({percent_text(x['percentage'])})" if x.get("percentage") is not None
                      else repair_display_name(x["name"], _KIND_BY_PANEL.get(panel), i18n.lang())
                      for x in row.get("panel_shares", {}).get(panel, [])]
            lines.append(f"- {i18n.panel_label(panel)}: {i18n.list_sep().join(values)}")
        lines.append("")
    print("\n".join(lines))


def _topmeta_ingame(facts, fmt: str) -> dict:
    """Current native snapshot, using the same strict dex join as the team comparison."""
    season, _ = resolve_season_rule(None, None)
    ranking = load_ranking_document(season, fmt)
    if not ranking.get("rows"):
        raise ValueError("current in-game ranking is unavailable for the Top Meta comparison")
    c = _dex_conn()
    if c is None:
        raise meta_topmeta.Unavailable("Top Meta comparison requires the sibling dex skill")

    def resolve_batch(kind, names):
        return {name: _dex.resolve_name(c, kind, name, fuzzy=False).get("canonical") for name in names}

    return facts.ingame_from_meta(ranking, load_details(season, fmt), resolve_batch)


def _topmeta_limit(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("topmeta --limit must be a positive integer")
    return value


def command_topmeta(args: argparse.Namespace) -> None:
    season, rule = resolve_season_rule(args.season, args.rule)
    if args.view == "full" and args.limit is not None:
        args.parser.error("topmeta --limit only limits a summary; omit it with --view full")
    names = list(args.pokemon or []) + list(args.pokemon_pos or [])
    try:
        c = _dex_conn()
        if c is None:
            raise meta_topmeta.Unavailable("Top Meta requires the sibling dex skill for canonical names")
        records = [_dex.resolve_name(c, "pokemon", name) for name in names] if names else None
        result = meta_topmeta.query(args.format, season, rule, args.scope, records,
                                   lambda facts: _topmeta_ingame(facts, args.format),
                                   view=args.view, limit=args.limit or 6)
    except (meta_topmeta.Unavailable, ImportError) as exc:
        _emit_meta_error("topmeta", "engine_unavailable", str(exc))
        raise SystemExit(1) from exc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        _emit_meta_error("topmeta", "authority_mismatch", f"published Top Meta data cannot answer this query: {exc}")
        raise SystemExit(1) from exc
    emit(result, "json")
    if any((q.get("error") or {}).get("code") == "unsupported_mechanic" for q in result.get("queries") or []):
        raise SystemExit(1)


# Machine-readable I/O contract (dev/conventions.md), emitted by `schema`. Pinned by the
# meta contract test so it can't drift from what the CLI actually returns.
META_SCHEMA = {
    "skill": "pokemon-champions-meta",
    "contract": "dev/conventions.md",
    "identity": {"name": "English join key", "name_zh": "中文", "name_ja": "日本語", "slug": "lowercase"},
    "stat_keys": ["hp", "atk", "def", "spa", "spd", "spe"],
    "casing": "move type/category are Title-case",
    "dependencies": {"dex": "canonical naming authority", "team": "optional: topmeta alone reads its published data/top_meta tables and pure comparison/projection modules; other commands do not require team"},
    "error_shape": {"ok": False, "query": "<input>", "error": {"code": "not_found", "message": "<str>"}},
    "flags": "--format single|double = BATTLE format (compat alias: --game-format, matching team.py); "
             "--output md|json = OUTPUT format. (team.py uses --game-format/--format for the same two "
             "meanings — the alias exists so the asymmetry can't bite cross-skill orchestration.)",
    "commands": {
        "inference-prior": "--pokemon <name> --format single|double [--season --rule] -> inference_prior.v1 with canonical nature/item/ability entries from the species' first ten in-game detail rows at >=1%; Mega uses base-species panel. JSON only",
        "ranking": "--format single|double [--season --rule --limit] -> {season,rule,format,rows:[pokemon row]}",
        "detail": "--format <single|double> [--pokemon] <name ...> [--panel] -> detail(1) | list(>1; misses -> error_shape)",
        "search": "[--format single|double|both (default both)] [--panel --name --type --category "
                  "--min-usage --limit] -> [flattened panel rows]. --type/--category apply to the move "
                  "panel only; unknown --panel -> bad_input. OR `--where '<json>'` for a boolean "
                  "AND/OR/NOT query (see where_query).",
        "compare": "--pokemon <name> -> {single:{found,rank,updated_at,panel_shares,...},double:{...}}; panel_shares keeps each format's own per-Pokemon percentages (found:false = not ranked there)",
        "who-uses": "--kind move|item|ability|nature --entry <name> --format single|double [--limit N] -> {pokemon,low_usage_pokemon,matched,omitted_below_1pct,percentage_basis:'share_within_each_pokemon'}; usage top 60 and lower ranks stay separate, JSON only",
        "trend": "--pokemon <name> --format single|double [--season --rule] -> stored rank_history and per-panel first/latest usage_shifts; null means unranked/not listed, missing store -> not_found, JSON only",
        "movers": "--format single|double [--season --rule --limit N] -> risers/fallers/new_in_top from first to latest stored rank trend; last_update counts only the newest report, JSON only",
        "topmeta": "--format single|double [--scope season|rule|high] [--pokemon <name ...>] "
                   "[--season --rule] [--view summary|full (default summary)] [--limit N (summary only, default 6)] "
                   "-> team top_meta.v1 counts + current in-game comparison. Read-only dependency on sibling team tables/code; "
                   "missing team -> engine_unavailable. Summary discloses omitted counts. queries[] preserves requested "
                   "forms and fuzzy metadata. Mega-only distributions unavailable in species aggregates report "
                   "unsupported_mechanic (exit 1); no base-form substitution. JSON only.",
        "ko": "--format single|double [--pokemon <name ...>] [--panel ko_targets|koed_by|ko_moves|"
              "koed_by_moves] -> {season,rule,format,updated_at,coverage,...row}. The KO axis: who "
              "knocks whom out. Separate file family and separate upstream snapshot from "
              "ranking/details, so `updated_at` here is its own. With no --pokemon it returns "
              "coverage only. A season with no KO snapshot collected is a graceful not_found "
              "(exit 0), NOT an empty result.",
        "ko-insights": "--format single|double --pokemon <name ...> [--season --rule] -> "
                       "observed_ko_relation.v1 JSON: bidirectional KO 4-tuple x usage exposure "
                       "buckets (overrepresented_threats / asymmetric_favorable / "
                       "asymmetric_unfavorable / mutual_exchanges / high_exposure_baseline) + "
                       "koed_by_moves physical/special death_profile. Facts only.",
        "report": "--format single|double|both [--season --rule] -> the factual update report "
                  "(rank_moves/new_entries/dropped/config_changes vs the previous snapshot) as "
                  "{season,rule,format,reports:{<fmt>:<report json>}}. The canonical way to read "
                  "report_<season>_<fmt>.json (no hand-built path); default --output json.",
        "schema": "this contract",
    },
    "where_query": {
        "flag": "search `--where '<json>'` (or '-' for stdin); overrides the AND-only shorthand. Malformed "
                "query -> bad_input error_shape (exit 1); a valid 0-match query is a normal empty list.",
        "grammar": "a node is a SINGLE-key object: {\"and\":[node,...]} | {\"or\":[node,...]} | {\"not\":node} "
                   "| a leaf {\"<field>\":<value>}. Nest freely.",
        "leaves": "name / pokemon (dex cross-language alias match) / type / category / "
                  "usage|rank|entry_rank (numeric expr like >=10 or a bare number) / panel.",
        "output": "same bare panel-row list as the shorthand; unresolved leaves are surfaced on stderr.",
        "example": "{\"and\":[{\"panel\":\"moves\"},{\"type\":\"Fire\"},{\"or\":[{\"category\":\"Special\"},"
                   "{\"usage\":\">=20\"}]}]}",
    },
    "shapes": {
        "inference_prior": "inference_prior.v1 {pokemon,base_species,season,rule,format,updated_at,source:'in_game_species_detail',panel_limit:10,min_percentage:1,panels:{natures,items,abilities:[{name,percentage,rank}]},name_resolution?}; source percentages are not renormalized; entries are not filtered for the requested battle form's legal abilities or Mega stone; empty panels mean the consumer must apply its documented fallback",
        "topmeta": "top_meta.v1 {population,format,rule,season,scope,partitions,sample:{teams,sets},built_at,compared_with,thresholds,criteria?/composition?,ranking,species,data_granularity:'species_aggregate',queries?:[{query,canonical,match_type,score,ok,name?,error?,available_reference?}],view?/projection?}. Each panel retains n/tier; summary truncation carries counts; queries remain aligned to supplied names.",
        "ranking_row": "{rank, name, name_zh, name_ja, slug, pokemon, pokemon_en, pokemon_ja}",
        "detail": "{rank, name, name_zh, name_ja, slug, panels:{moves,items,abilities,natures,partners,spreads}}",
        "move_entry": "{rank, name, name_ja, key, percentage:float, type:Title, category:Title, power:int|null}",
        "spread_entry": "{rank, hp,atk,def,spa,spd,spe:int, percentage:float}",
        "ko_row": "{rank, name, name_zh, name_ja, slug, pokedex_no, panels:{ko_targets, koed_by, "
                  "ko_moves, koed_by_moves}, panel_reused_from?:{<panel>:{season,rule,format,"
                  "updated_at,snapshot_id,reason:'current_zero_records'}}}",
        "ko_object_entry": "{rank, key:'<national dex no>', name:zh, name_ja, name_en}. SPECIES-level "
                           "in the public contract, and carries NO percentage. name/name_ja use the "
                           "dex species name; ambiguous split species also carry form_rep.",
        "ko_coverage": "{opponents, opponent_identity:'national_dex', opponent_depth, move_share:"
                       "'absent'|'ranked_pct', move_depth, rows, rows_with_move_share}. A `null` "
                       "ko_moves/koed_by_moves panel means NOT COLLECTED (move_share:'absent'); an "
                       "empty list means confirmed zero with no historical fallback. Optional "
                       "move_share_capture is same_snapshot_bulk_export, mixed_snapshot_bulk_exports "
                       "or independent_bulk (legacy: same_snapshot_detail_pages). A mixed capture "
                       "has rows_with_retained_ko and per-row panel_reused_from instead of a "
                       "file-wide move_share_snapshot_id; each retained panel keeps its donor clock.",
        "name_resolution": "on a TYPO'd query only, detail/compare/ko add {query, resolved_name, name_resolution:{match_type:'fuzzy', score, distance, from}}; an exact query omits all three. Pokemon queries use the public dex exact/Mega-compose/fuzzy resolver; explicit forms never fall back to the base",
    },
}


def command_schema(args: argparse.Namespace) -> None:
    print(json.dumps(META_SCHEMA, ensure_ascii=False, indent=2))


def main() -> int:
    parser = argparse.ArgumentParser()
    # Shared --lang on every subcommand (precedence: flag > POKEMON_CHAMPIONS_LANG env > en). Localizes
    # md labels / error prose only; --output json stays language-invariant.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--lang", choices=list(i18n.LANGS),
                        help="output language for md labels/errors (default: env POKEMON_CHAMPIONS_LANG or en)")
    sub = parser.add_subparsers(dest="command", required=True)
    schema_p = sub.add_parser("schema", parents=[common])
    schema_p.add_argument("--output", choices=["md", "json"], default="json")  # ignored; uniform CLI
    schema_p.set_defaults(func=command_schema)

    ranking = sub.add_parser("ranking", parents=[common])
    # --game-format is a compat ALIAS for --format (battle format), matching team.py's flag name —
    # the asymmetry is a documented high-frequency trap for cross-skill orchestration
    # (conventions.md §2). dest stays "format"; --format remains canonical.
    ranking.add_argument("--format", "--game-format", choices=["single", "double"], required=True)
    ranking.add_argument("--season")
    ranking.add_argument("--rule")
    ranking.add_argument("--limit", type=int, default=20)
    ranking.add_argument("--output", choices=["md", "json"], default="md")
    ranking.set_defaults(func=command_ranking)

    who = sub.add_parser("who-uses", parents=[common])
    who.add_argument("--kind", choices=["move", "item", "ability", "nature"], required=True)
    who.add_argument("--entry", required=True)
    who.add_argument("--format", "--game-format", choices=["single", "double"], required=True)
    who.add_argument("--season")
    who.add_argument("--rule")
    who.add_argument("--limit", type=int, default=15)
    who.add_argument("--output", choices=["json"], default="json")
    who.set_defaults(func=command_who_uses)

    trend = sub.add_parser("trend", parents=[common])
    trend.add_argument("--pokemon", required=True)
    trend.add_argument("--format", "--game-format", choices=["single", "double"], required=True)
    trend.add_argument("--season")
    trend.add_argument("--rule")
    trend.add_argument("--output", choices=["json"], default="json")
    trend.set_defaults(func=command_trend)

    movers = sub.add_parser("movers", parents=[common])
    movers.add_argument("--format", "--game-format", choices=["single", "double"], required=True)
    movers.add_argument("--season")
    movers.add_argument("--rule")
    movers.add_argument("--limit", type=int, default=6)
    movers.add_argument("--output", choices=["json"], default="json")
    movers.set_defaults(func=command_movers)

    top = sub.add_parser("topmeta", parents=[common])
    top.add_argument("pokemon_pos", nargs="*")
    top.add_argument("--format", "--game-format", choices=["single", "double"], required=True)
    top.add_argument("--scope", choices=["season", "rule", "high"], default="season")
    top.add_argument("--pokemon", "--species", nargs="+")
    top.add_argument("--season")
    top.add_argument("--rule")
    top.add_argument("--view", choices=["summary", "full"], default="summary")
    top.add_argument("--limit", type=_topmeta_limit)
    top.add_argument("--output", choices=["json"], default="json")
    top.set_defaults(func=command_topmeta, parser=top)

    detail = sub.add_parser("detail", parents=[common])
    detail.add_argument("pokemon_pos", nargs="*",
                        help="Pokémon names; convenience alias for --pokemon")
    detail.add_argument("--format", "--game-format", choices=["single", "double"], required=True)
    detail.add_argument("--season")
    detail.add_argument("--rule")
    detail.add_argument("--pokemon", nargs="+",
                        help="one or more names; with >1 name the json output is a list (data files "
                             "loaded once) so callers can fetch many panels in a single process")
    detail.add_argument("--panel")
    detail.add_argument("--output", choices=["md", "json"], default="md")
    detail.set_defaults(func=command_detail, parser=detail)

    inference_prior = sub.add_parser("inference-prior", parents=[common])
    inference_prior.add_argument("--pokemon", required=True)
    inference_prior.add_argument("--format", "--game-format", choices=["single", "double"], required=True)
    inference_prior.add_argument("--season")
    inference_prior.add_argument("--rule")
    inference_prior.add_argument("--output", choices=["json"], default="json")
    inference_prior.set_defaults(func=command_inference_prior)

    search = sub.add_parser("search", parents=[common])
    search.add_argument("--format", "--game-format", choices=["single", "double", "both"], default="both")
    search.add_argument("--season")
    search.add_argument("--rule")
    search.add_argument("--panel")
    search.add_argument("--name", action="append", default=[])
    search.add_argument("--type")
    search.add_argument("--category")
    search.add_argument("--min-usage", type=float)
    search.add_argument("--where", help="a boolean JSON query — AND/OR/NOT over leaf conditions "
                        '{"<field>":<value>} (name/pokemon/type/category/usage/rank/entry_rank/panel); '
                        "overrides the AND-only shorthand; '-' reads the JSON from stdin. "
                        'e.g. \'{"and":[{"panel":"items"},{"or":[{"name":"突击背心"},{"name":"讲究围巾"}]}]}\'')
    search.add_argument("--limit", type=int, default=50)
    search.add_argument("--output", choices=["md", "json"], default="md")
    search.set_defaults(func=command_search)

    ko = sub.add_parser("ko", parents=[common])
    ko.add_argument("pokemon_pos", nargs="*", help="Pokemon names; convenience alias for --pokemon")
    ko.add_argument("--format", "--game-format", choices=["single", "double"], required=True)
    ko.add_argument("--season")
    ko.add_argument("--rule")
    ko.add_argument("--pokemon", nargs="+",
                    help="one or more names; with >1 name the json output is a list. With NO name "
                         "the command answers with this snapshot's coverage only.")
    ko.add_argument("--panel",
                    help="ko_targets (alias beats) | koed_by (alias counters) | ko_moves | "
                         "koed_by_moves")
    ko.add_argument("--output", choices=["md", "json"], default="md")
    ko.set_defaults(func=command_ko)

    ko_ins = sub.add_parser("ko-insights", parents=[common])
    ko_ins.add_argument("pokemon_pos", nargs="*", help="Pokemon names; convenience alias for --pokemon")
    ko_ins.add_argument("--format", "--game-format", choices=["single", "double"], required=True)
    ko_ins.add_argument("--season")
    ko_ins.add_argument("--rule")
    ko_ins.add_argument("--pokemon", nargs="+")
    ko_ins.add_argument("--output", choices=["json"], default="json")
    ko_ins.set_defaults(func=command_ko_insights)

    compare = sub.add_parser("compare", parents=[common])
    compare.add_argument("--season")
    compare.add_argument("--rule")
    compare.add_argument("--pokemon", required=True)
    compare.add_argument("--output", choices=["md", "json"], default="md")
    compare.set_defaults(func=command_compare)

    report = sub.add_parser("report", parents=[common])
    report.add_argument("--format", "--game-format", choices=["single", "double", "both"], default="both")
    report.add_argument("--season")
    report.add_argument("--rule")
    report.add_argument("--output", choices=["md", "json"], default="json")
    report.set_defaults(func=command_report)

    args = parser.parse_args()
    i18n.set_lang(getattr(args, "lang", None))
    try:
        args.func(args)
    except EnvironmentResolutionError as exc:
        query = f"{getattr(args, 'season', None) or 'current'}/{getattr(args, 'format', 'both')}"
        if args.command == "report":
            _emit_meta_error(query, "not_found", str(exc))
            return 0
        _emit_meta_error(query, "unknown_format", str(exc))
        return 1
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BrokenPipeError:
        sys.exit(0)
