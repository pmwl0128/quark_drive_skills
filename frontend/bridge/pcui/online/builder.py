"""Online builder-wizard orchestration: grounded evidence -> LLM assembly -> deterministic
validation, diagnosis & matchup evaluation -> BuilderResultDto.

Pipeline:
    form -> make_context -> frame + meta/repset/dex grounding
         -> LLM assemble (1..3 candidates in one shared-prefix conversation, deterministic
            dex canonicalization + legality pre-fix)
         -> slate-evaluate (validate_team + diagnose + top-K matchup battery; at most one
            LLM repair round per failing candidate)
         -> rationale cleanup -> BuilderResultDto
"""
from __future__ import annotations

import json
import random
import re
import secrets
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .. import mappers
from . import prose_gate
from .provider import ChatResult, LlmProvider, LlmUnavailable
from .qa import _drop_name_glosses, _scrub_internal_tokens, prune, spread_from_sps

BUILDER_DEADLINE_SECONDS = 420.0
BUILDER_LLM_TIMEOUT = 90.0
BUILDER_THINKING_LLM_TIMEOUT = 180.0
BUILDER_TEAM_TIMEOUT = 240.0
BUILDER_MAX_TEAM_TOKENS = 1800
BUILDER_THINKING_MAX_TEAM_TOKENS = 8000
BUILDER_MAX_REPAIRS = 1
BUILDER_TOP_K = 30
BUILDER_CANDIDATES = 2
CANDIDATE_LABELS = ("A", "B", "C")
GOAL_MAX_CHARS = 300
GOAL_TARGETS = 3
GOAL_ANSWER_SETS = 3
OFFERED_FRAMES = 3
SEEN_TEAMS = 6

PRUNE_SKELETON = {"list_cap": 8, "str_cap": 300}
PRUNE_DETAIL = {"list_cap": 10, "str_cap": 120}
PRUNE_PROBLEMS = {"list_cap": 10, "str_cap": 400}
MAX_DETAIL_SPECIES = 14

ASSUMPTION_TEXT = {
    "use_case_ladder": "use case defaulted to general ladder play (profile default)",
    "no_theme": "no theme or game plan was specified (profile default)",
    "from_scratch": "built from scratch — no starting team or fixed pool (profile default)",
    "no_benchmarks": "no extra numeric requirements — precise tuning was not run (profile default)",
    "single_candidate": "one candidate generated and pressure-tested against the top-K meta",
    "compared_candidates": "candidates assembled from frames drawn for this build and compared on facts",
    "drawn_frames": "reference frames were drawn weighted by metagame prevalence",
    "varied_from_seen": "teams already shown for the same brief were avoided where constraints allow",
    "goal_read": "the free-text goal was read for named Pokemon and high-level wording",
    "owned_no_mega": "the owned pool and locked forms allow no Mega registration",
    "owned_one_mega": "the owned pool and locked forms allow one Mega-capable species",
}

_PROVENANCE_KEYS = {
    "source", "confidence", "note", "notes", "sample_count", "fallback",
    "unknown_sample_count", "total_sample_count", "real_team_backed", "set_source",
    "set_confidence", "provenance", "evidence", "fetched_at", "spread_origin",
    "grounding_ref", "confidence_reason", "observed_facts", "observed_fillers",
}
_FILE_FIELDS = ("file", "context", "frame_output")
_SP_KEYS = ("hp", "atk", "def", "spa", "spd", "spe")

_OFFENSIVE_FILLERS = ["Life Orb", "Choice Scarf", "Focus Sash", "Lum Berry", "Sitrus Berry",
                      "Leftovers", "Rocky Helmet"]
_DEFENSIVE_FILLERS = ["Rocky Helmet", "Sitrus Berry", "Leftovers", "Lum Berry", "Focus Sash",
                      "Choice Scarf", "Life Orb"]
_OFFENSIVE_FLAVOR = {"Life Orb", "Choice Scarf"}
_DEFENSIVE_FLAVOR = {"Leftovers", "Sitrus Berry", "Rocky Helmet"}


class BuilderFailed(RuntimeError):
    def __init__(self, code: str, tokens: int = 0):
        super().__init__(code)
        self.code = code
        self.tokens = tokens


@dataclass
class BuilderForm:
    format: str
    anchor: str | None = None
    anchor_is_mega: bool = False
    posture: str = "balance"
    owned: list[str] = field(default_factory=list)
    avoid: list[str] = field(default_factory=list)
    wants: list[str] = field(default_factory=list)
    lang: str = "zh"
    goal: str = ""
    candidates: int = BUILDER_CANDIDATES
    seen: list[list[str]] = field(default_factory=list)
    seed: int | None = None


def strip_provenance(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: strip_provenance(v) for k, v in obj.items() if k not in _PROVENANCE_KEYS}
    if isinstance(obj, list):
        return [strip_provenance(v) for v in obj]
    return obj


def _base_of(name: str) -> str:
    row = mappers._conn().execute(
        "select base_species from pokemon where canonical = ? and is_mega = 1", (name,)).fetchone()
    return row[0] if row else name


def _form_of(member: dict) -> str:
    species, item = member.get("species"), member.get("item")
    if isinstance(species, str) and isinstance(item, str) and not species.startswith("Mega "):
        try:
            conn = mappers._conn()
            row = conn.execute(
                "select base_species from pokemon where canonical = ? and is_mega = 0",
                (species,)).fetchone()
            if row is not None:
                for mf in mappers._dex.mega_forms_for(conn, species, row[0]):
                    if mf.get("required_item") == item:
                        return str(mf["name"])
        except Exception:
            pass
    return species if isinstance(species, str) else ""


def _mega_forms(bases: list[str], form: BuilderForm) -> list[str]:
    conn = mappers._conn()
    anchor_base = _base_of(form.anchor) if form.anchor else None
    owned_megas: set[str] | None = None
    if form.owned:
        owned_megas = set(form.owned)
        for owned in form.owned:
            if owned.startswith("Mega "):
                continue
            orow = conn.execute(
                "select base_species from pokemon where canonical = ? and is_mega = 0",
                (owned,)).fetchone()
            if orow is not None:
                for mf in mappers._dex.mega_forms_for(conn, owned, orow[0]):
                    owned_megas.add(str(mf["name"]))
    out: list[str] = []
    for base in bases:
        if base.startswith("Mega "):
            rows = conn.execute(
                "select canonical, base_species from pokemon where is_mega = 1 and canonical = ?",
                (base,)).fetchall()
        else:
            brow = conn.execute(
                "select base_species from pokemon where canonical = ? and is_mega = 0",
                (base,)).fetchone()
            if brow is None:
                rows = conn.execute(
                    "select canonical, base_species from pokemon where is_mega = 1 and base_species = ? order by canonical",
                    (base,)).fetchall()
            else:
                megas = mappers._dex.mega_forms_for(conn, base, brow[0])
                root = brow[0] or base
                rows = [(str(mf["name"]), str(root)) for mf in megas]
        for name, root in rows:
            if name in out or name in form.avoid or root in form.avoid or base in form.avoid:
                continue
            if root == anchor_base and name != form.anchor:
                continue
            if owned_megas is not None and name not in owned_megas:
                continue
            out.append(name)
    return out


def _mega_bases(form: BuilderForm) -> list[str] | None:
    try:
        return list(dict.fromkeys(_base_of(name) for name in _mega_forms(list(form.owned), form)))
    except Exception:
        return None


def make_context(form: BuilderForm) -> tuple[dict, list[str]]:
    ctx: dict[str, Any] = {
        "format": form.format,
        "style_lean": form.posture,
        "meta_conformance": "proven",
        "mega_posture": "environment",
    }
    assumptions = ["use_case_ladder"]
    if form.wants:
        ctx["wants"] = list(form.wants)
    if not form.wants and not form.goal:
        assumptions.append("no_theme")
    if form.goal:
        assumptions.append("goal_read")
    if form.anchor:
        ctx["locked"] = [form.anchor]
        if form.anchor_is_mega:
            ctx["keep_mega"] = form.anchor
    if form.owned:
        ctx["owned"] = list(form.owned)
        ctx["owned_only"] = True
        reachable = _mega_bases(form)
        if reachable is not None and len(reachable) < 2:
            ctx["mega_posture"] = "single" if reachable else "none"
            assumptions.append("owned_one_mega" if reachable else "owned_no_mega")
    else:
        assumptions.append("from_scratch")
    if form.avoid:
        ctx["avoid"] = list(form.avoid)
    assumptions.append("no_benchmarks")
    return ctx, assumptions


def _team_session(pool: Any, ops: list[dict], deadline: float) -> list[dict]:
    rem = deadline - time.monotonic()
    if rem <= 5:
        raise BuilderFailed("deadline")
    with tempfile.TemporaryDirectory(prefix="pcweb-builder-") as tmp:
        tmp_dir = Path(tmp)
        spec_ops = []
        for i, op in enumerate(ops):
            out = dict(op)
            for f in _FILE_FIELDS:
                if f in out and isinstance(out[f], (dict, list)):
                    p = tmp_dir / f"op{i}-{f}.json"
                    p.write_text(json.dumps(out[f], ensure_ascii=False), encoding="utf-8")
                    out[f] = str(p)
            spec_ops.append(out)
        spec = tmp_dir / "session.json"
        spec.write_text(json.dumps(spec_ops, ensure_ascii=False), encoding="utf-8")
        doc = pool.request_json("team", ["session", str(spec)], None,
                                timeout=min(BUILDER_TEAM_TIMEOUT, rem))
    if not isinstance(doc, list) or len(doc) != len(ops):
        raise BuilderFailed("internal")
    return doc


def _op_result(entry: dict, allow_rc: tuple[int, ...] = (0,)) -> dict:
    if not isinstance(entry, dict) or "error" in entry or entry.get("rc") not in allow_rc \
            or not isinstance(entry.get("result"), dict) or "refused" in entry["result"]:
        raise BuilderFailed("internal")
    return entry["result"]


def _detail_for_model(dto: dict) -> dict:
    panels = dto.get("panels") or {}

    def slim(entries: Any, keep: tuple[str, ...] = ()) -> list[dict]:
        return [{"name": e.get("name"), "percentage": e.get("percentage"),
                 **{k: e[k] for k in keep if e.get(k) is not None}}
                for e in (entries or []) if isinstance(e, dict)]

    items = slim(panels.get("items"))
    ordinary_items = [it for it in items
                      if _form_of({"species": dto.get("name"), "item": it.get("name")}) == dto.get("name")]
    return {
        "species": dto.get("name"), "rank": dto.get("rank"),
        "moves": slim(panels.get("moves"), ("type", "category", "power")),
        "items": ordinary_items,
        **({"item_scope": "ordinary form only; original species-level percentages, not renormalized"}
           if ordinary_items != items else {}),
        "abilities": slim(panels.get("abilities")),
        "natures": slim(panels.get("natures")),
        "spreads": (panels.get("spreads") or [])[:4],
    }


def _mega_options(pool: Any, form: BuilderForm, bases: list[str], deadline: float) -> list[dict]:
    if form.anchor and form.anchor not in bases:
        bases = [form.anchor, *bases]
    try:
        megas = _mega_forms(bases, form)
    except Exception:
        return []
    if not megas:
        return []
    try:
        batch = _team_session(
            pool, [{"op": "repset", "species": m, "format": form.format, "max_clusters": 1} for m in megas[:8]],
            deadline)
    except BuilderFailed:
        return []
    options: list[dict] = []
    sampled: set[str] = set()
    for name, entry in zip(megas[:8], batch):
        arch = ((entry.get("result") if isinstance(entry, dict) else None) or {}).get("archetypes") or []
        if not arch or not isinstance(arch[0], dict) or arch[0].get("species") != name:
            continue
        a = arch[0]
        sampled.add(name)
        options.append({
            "species": a.get("species") or name, "item": a.get("item"), "ability": a.get("ability"),
            "nature": a.get("nature"), "moves": a.get("moves") or [], "spread": spread_from_sps(a.get("sps")),
        })
    missing = [m for m in megas[:8] if m not in sampled]
    if missing:
        try:
            doc = pool.request_json("dex", ["batch", "pokemon", *missing, "--format", "json"],
                                    timeout=min(30.0, max(1.0, deadline - time.monotonic())))
        except Exception:
            doc = []
        for e in doc if isinstance(doc, list) else []:
            if isinstance(e, dict) and e.get("name") and e.get("required_item"):
                options.append({
                    "species": e["name"], "item": e["required_item"],
                    "ability": (e.get("abilities") or [None])[0], "nature": None, "moves": [], "spread": None,
                })
    return options


def _ground(pool: Any, form: BuilderForm, skeletons: list[dict], deadline: float) -> dict:
    rem = lambda: max(1.0, deadline - time.monotonic())  # noqa: E731
    species: list[str] = []
    try:
        pool_megas = set(_mega_forms(list(form.owned), form)) if form.owned else set()
    except Exception:
        pool_megas = set()

    def add(name: Any) -> None:
        if isinstance(name, str) and name and name not in species and name not in form.avoid \
                and (not form.owned or name in form.owned or name in pool_megas):
            species.append(name)

    add(form.anchor)
    for sk in skeletons:
        for cand in (sk.get("core_candidates") or []):
            add(cand.get("species"))
    detail_names = [n for n in species if not n.startswith("Mega ")]
    try:
        rank = pool.request_json("meta", ["ranking", "--format", form.format, "--limit", "20", "--output", "json"],
                                 timeout=min(30.0, rem()))
        top = [r["name"] for r in mappers.map_ranking(rank).get("rows", []) if isinstance(r, dict) and r.get("name")]
    except Exception:
        top = []
    for name in top:
        if len(detail_names) >= MAX_DETAIL_SPECIES:
            break
        if (not form.owned or name in form.owned) and name not in detail_names and name not in form.avoid:
            detail_names.append(name)
            add(name)
    for name in form.owned:
        if len(detail_names) >= MAX_DETAIL_SPECIES:
            break
        try:
            base = _base_of(name)
        except Exception:
            base = name
        if base not in detail_names and base not in form.avoid:
            detail_names.append(base)
            add(name)
    details: dict[str, Any] = {}
    for name in detail_names[:MAX_DETAIL_SPECIES]:
        try:
            doc = pool.request_json("meta", ["detail", "--format", form.format, "--pokemon", name, "--output", "json"],
                                    timeout=min(30.0, rem()))
            if isinstance(doc, dict) and not doc.get("error"):
                details[name] = prune(_detail_for_model(mappers.map_detail(doc)), **PRUNE_DETAIL)
        except Exception:
            continue
    mega_options = _mega_options(pool, form, species, deadline)
    anchor_facts = None
    if form.anchor and form.anchor not in details and form.anchor not in {o.get("species") for o in mega_options}:
        try:
            doc = pool.request_json("dex", ["pokemon", form.anchor, "--format", "json"], timeout=min(30.0, rem()))
            if isinstance(doc, dict) and doc.get("name"):
                anchor_facts = {"species": doc["name"], "types": doc.get("types") or [],
                                "abilities": doc.get("abilities") or [], "learnset": doc.get("moves") or [],
                                **({"required_item": doc["required_item"]} if doc.get("required_item") else {})}
        except Exception:
            anchor_facts = None
    return {"usage_details": details, "mega_options": mega_options, "anchor_dex_facts": anchor_facts}


def _registration_guidance(ctx: dict, skeletons: list[dict]) -> dict:
    frames = []
    for sk in skeletons:
        facts = sk.get("observed_facts") or {}
        ref = facts.get("mega_registration_reference") or {}
        dist = ref.get("distribution") or facts.get("observed_mega_slots") or {}
        buckets = dist.get("buckets") or {}
        shares = {k: float(b.get("share") or 0) for k, b in buckets.items() if isinstance(b, dict)}
        peak = max(shares.values(), default=0)
        frames.append({
            "frame_id": sk.get("frame_id"),
            "modal_buckets": [k for k, sh in shares.items() if peak > 0 and sh == peak],
            "confidence": ref.get("confidence"), "basis": ref.get("basis"),
            "sample_count": dist.get("sample_count", 0),
            "unknown_sample_count": dist.get("unknown_sample_count", 0),
        })
    return {"posture": ctx.get("mega_posture") or "environment", "frames": frames}


SYSTEM_PROMPT = """\
You are the team-assembly engine of a Pokemon Champions team-building site.
Receive ONE JSON document (constraints, grounded frame skeletons, usage details) and output ONE team as STRICT JSON only:
{"frame_id": "<skeleton id>", "pokemon": [exactly 6 members], "rationale": "3-5 plain-text sentences in output_language explaining how the team plays, key synergies and trade-offs. Name every Pokemon/move/item/ability in ENGLISH CANONICAL form once without parenthesised translations; never mention frame ids or internal field names."}
Each member: {"species": "...", "item": "...", "ability": "...", "nature": "...", "moves": ["...", up to 4], "spread": {"hp":0,"atk":0,"def":0,"spa":0,"spd":0,"spe":0}}
Rules:
- Use ONLY species, moves, items, abilities and natures from the input (skeletons, usage_details, mega_options, locked/anchor_dex_facts). SP per stat 0-32, total <= 66. Item Clause applies.
- Honor locked (exact form), avoid, exclude_tactics, owned/owned_only, wants, mega_registration and already_shown.
- For Mega forms copy mega_options (if moves are empty, use base species usage_details moves/nature/spread).
- On repair, fix every listed problem and return that candidate only in the same strict JSON shape.
"""

BUILDER_THINKING_SYSTEM_PROMPT = SYSTEM_PROMPT + (
    "\nThinking mode: write `rationale` as 3 short plain-text paragraphs separated by blank lines (7-10 sentences).\n"
)


def _extract_json(text: str) -> dict | None:
    start = text.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            ch = text[i]
            if in_str:
                esc = (not esc and ch == "\\")
                if not esc and ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        doc = json.loads(text[start:i + 1])
                        return doc if isinstance(doc, dict) else None
                    except ValueError:
                        break
        start = text.find("{", start + 1)
    return None


def _clamp_sp(v: Any) -> int:
    try:
        return max(0, min(32, int(v or 0)))
    except (TypeError, ValueError):
        return 0


def _clean_members(doc: dict) -> tuple[list[dict], str | None]:
    members: list[dict] = []
    for raw in (doc.get("pokemon") or [])[:6]:
        if not isinstance(raw, dict) or not isinstance(raw.get("species"), str):
            continue
        sp = raw.get("spread") if isinstance(raw.get("spread"), dict) else {}
        members.append({
            "species": raw["species"].strip(),
            "item": raw["item"].strip() if isinstance(raw.get("item"), str) else None,
            "ability": raw["ability"].strip() if isinstance(raw.get("ability"), str) else None,
            "nature": raw["nature"].strip() if isinstance(raw.get("nature"), str) else None,
            "moves": [m for m in (raw.get("moves") or []) if isinstance(m, str) and m][:4],
            "spread": {k: _clamp_sp(sp.get(k)) for k in _SP_KEYS},
            "tera": None, "completeness": None,
        })
    fid = doc.get("frame_id")
    return members, fid if isinstance(fid, str) and fid else None


def canonicalize_members(pool: Any, members: list[dict], deadline: float) -> None:
    buckets: dict[str, set[str]] = {"pokemon": set(), "item": set(), "ability": set(), "nature": set(), "move": set()}
    for m in members:
        buckets["pokemon"].add(m["species"])
        for k, field_name in (("item", "item"), ("ability", "ability"), ("nature", "nature")):
            if m.get(field_name):
                buckets[k].add(m[field_name])
        buckets["move"].update(m.get("moves") or [])
    canon: dict[tuple[str, str], str] = {}
    for kind, names in buckets.items():
        pending = [n for n in names if n and not n.startswith("-")]
        if not pending:
            continue
        try:
            doc = pool.request_json("dex", ["resolve", *pending[:100], "--format", "json", "--kind", kind],
                                    timeout=min(30.0, max(1.0, deadline - time.monotonic())))
        except Exception:
            continue
        for e in doc if isinstance(doc, list) else []:
            if isinstance(e, dict) and e.get("ok") and e.get("canonical"):
                canon[(kind, str(e.get("query")))] = str(e["canonical"])
    for m in members:
        m["species"] = canon.get(("pokemon", m["species"]), m["species"])
        for k in ("item", "ability", "nature"):
            if m.get(k):
                m[k] = canon.get((k, m[k]), m[k])
        m["moves"] = [canon.get(("move", mv), mv) for mv in m["moves"]]


def _is_offensive(member: dict) -> bool:
    sp = member.get("spread") or {}
    return (sp.get("atk") or 0) + (sp.get("spa") or 0) >= 32


def _item_suits(item: str, member: dict) -> bool:
    if item in _OFFENSIVE_FLAVOR:
        return _is_offensive(member)
    if item in _DEFENSIVE_FLAVOR:
        return not _is_offensive(member)
    return True


def _meet_mega_posture(members: list[dict], ctx: dict, mega_options: list[dict]) -> list[str]:
    if ctx.get("mega_posture") != "single":
        return []
    stones = {o.get("item") for o in mega_options if o.get("item")}
    if any(m.get("item") in stones or str(m.get("species") or "").startswith("Mega ") for m in members):
        return []
    for opt in mega_options:
        base = _base_of(str(opt.get("species") or ""))
        member = next((m for m in members if m.get("species") == base), None)
        if member is not None and opt.get("item"):
            fix = f"{member['species']}: item {member.get('item')} -> {opt['item']} (the owned pool's one Mega is registered)"
            member["item"] = opt["item"]
            return [fix]
    return []


def sanitize_members(pool: Any, members: list[dict], deadline: float) -> list[str]:
    fixes: list[str] = []
    species = sorted({m["species"] for m in members if m.get("species")})
    facts: dict[str, dict] = {}
    try:
        doc = pool.request_json("dex", ["batch", "pokemon", *species[:12], "--format", "json"],
                                timeout=min(30.0, max(1.0, deadline - time.monotonic())))
        facts = {str(e["name"]): e for e in (doc if isinstance(doc, list) else []) if isinstance(e, dict) and e.get("name")}
    except Exception:
        return fixes
    items = sorted({m["item"] for m in members if m.get("item")})
    legal_items: set[str] = set()
    if items:
        try:
            doc = pool.request_json("dex", ["resolve", *items[:12], "--format", "json", "--kind", "item"],
                                    timeout=min(30.0, max(1.0, deadline - time.monotonic())))
            legal_items = {str(e["canonical"]) for e in (doc if isinstance(doc, list) else [])
                           if isinstance(e, dict) and e.get("ok") and e.get("canonical")}
        except Exception:
            legal_items = set(items)
    held = {m["item"] for m in members if m.get("item")}
    for m in members:
        f = facts.get(m.get("species") or "")
        if not f:
            continue
        legal_ab = [a for a in (f.get("abilities") or []) if a]
        if legal_ab and m.get("ability") not in legal_ab:
            fixes.append(f"{m['species']}: ability {m.get('ability')} -> {legal_ab[0]} (not a legal ability)")
            m["ability"] = legal_ab[0]
        req = f.get("required_item")
        fillers = _OFFENSIVE_FILLERS if _is_offensive(m) else _DEFENSIVE_FILLERS
        if req and m.get("item") != req:
            fixes.append(f"{m['species']}: item {m.get('item')} -> {req} (Mega stone required)")
            held.discard(m.get("item") or "")
            m["item"] = req
            held.add(req)
        elif m.get("item") and m["item"] not in legal_items:
            bad = m["item"]
            pick = next((it for it in fillers if it not in held), None)
            if pick:
                fixes.append(f"{m['species']}: item {bad} -> {pick} (not in the Champions item pool)")
                held.discard(bad)
                m["item"] = pick
                held.add(pick)
        learnset = set(f.get("moves") or [])
        if learnset and m.get("moves"):
            legal_mv = [mv for mv in m["moves"] if mv in learnset]
            if legal_mv and len(legal_mv) < len(m["moves"]):
                dropped = [mv for mv in m["moves"] if mv not in learnset]
                fixes.append(f"{m['species']}: moves {', '.join(dropped)} dropped (not in its Champions learnset)")
                m["moves"] = legal_mv
    req_stones = {f.get("required_item") for f in facts.values() if f.get("required_item")}
    own_stone = lambda m: own if (own := (facts.get(m.get("species") or "") or {}).get("required_item")) and m.get("item") == own else None  # noqa: E731
    holders: dict[str, list[int]] = {}
    for i, m in enumerate(members):
        if m.get("item") and not own_stone(m) and m["item"] not in req_stones:
            holders.setdefault(m["item"], []).append(i)
    keeper = {it: next((i for i in idxs if _item_suits(it, members[i])), idxs[0]) for it, idxs in holders.items()}
    taken = {m.get("item") for m in members if own_stone(m)} | set(holders)
    for i, m in enumerate(members):
        it = m.get("item")
        if not it or own_stone(m) or (it not in req_stones and keeper.get(it) == i):
            continue
        fillers = _OFFENSIVE_FILLERS if _is_offensive(m) else _DEFENSIVE_FILLERS
        pick = next((x for x in fillers if x not in taken), None)
        if pick:
            why = "Mega stone of another species" if it in req_stones else "Item Clause duplicate"
            fixes.append(f"{m['species']}: item {it} -> {pick} ({why})")
            m["item"] = pick
            taken.add(pick)
    return fixes


_FRAME_WORD = {"zh": "参考骨架", "ja": "参考骨格", "en": "the reference frame"}
_EV_ALLOCATION = (
    (re.compile(r"(\d+)\s*(?:点\s*)?努力[值値]"), r"\1 SP"),
    (re.compile(r"努力[值値](?=\s*(?:偏向|分配|集中|放在|投入|配置|加在|拉满|偏重|全部|主要|配分|を|は|が|の配分))"), "SP"),
    (re.compile(r"(\d+)\s*EVs?\b"), r"\1 SP"),
    (re.compile(r"\bEVs?(?= (?:spread|investment|allocation))", re.IGNORECASE), "SP"),
)


def _clean_rationale(text: str, lang: str, frame_ids: set) -> str:
    lang = lang if lang in _FRAME_WORD else "en"
    for fid in sorted((f for f in frame_ids if isinstance(f, str) and f), key=len, reverse=True):
        lead = r"\s*" if lang != "en" else r"(?:\b(?:the\s+)?(?:frame|skeleton)\s+)?"
        tail = r"\s*" if lang != "en" else ""
        text = re.sub(rf"{lead}\b{re.escape(fid)}\b{tail}", _FRAME_WORD[lang], text)
    for pat, repl in _EV_ALLOCATION:
        text = pat.sub(repl, text)
    return _drop_name_glosses(_scrub_internal_tokens(text, lang)).strip()


class _Assembler:
    def __init__(self, provider: LlmProvider, deadline: float, thinking: bool = False):
        self.provider = provider
        self.deadline = deadline
        self.thinking = thinking or bool(getattr(provider, "thinking_enabled", False))
        prompt = BUILDER_THINKING_SYSTEM_PROMPT if self.thinking else SYSTEM_PROMPT
        self.messages: list[dict] = [{"role": "system", "content": prompt}]
        self.tokens = 0
        self.metrics = {"promptTokens": 0, "completionTokens": 0, "cacheHitTokens": 0, "llmCalls": 0}

    def ask(self, payload: dict) -> tuple[list[dict], str | None, str]:
        self.messages.append({"role": "user", "content": json.dumps(payload, ensure_ascii=False)})
        for attempt in (0, 1):
            rem = self.deadline - time.monotonic()
            if rem <= 1:
                raise BuilderFailed("deadline", self.tokens)
            try:
                res: ChatResult = self.provider.chat(
                    self.messages, [],
                    max_tokens=BUILDER_THINKING_MAX_TEAM_TOKENS if self.thinking else BUILDER_MAX_TEAM_TOKENS,
                    tool_choice="none",
                    timeout=min(BUILDER_THINKING_LLM_TIMEOUT if self.thinking else BUILDER_LLM_TIMEOUT, rem))
            except LlmUnavailable as e:
                e.tokens = self.tokens
                raise
            self.tokens += res.prompt_tokens + res.completion_tokens
            self.metrics["promptTokens"] += res.prompt_tokens
            self.metrics["completionTokens"] += res.completion_tokens
            self.metrics["cacheHitTokens"] += res.cache_hit_tokens
            self.metrics["llmCalls"] += 1
            content = str(res.message.get("content") or "")
            self.messages.append({"role": "assistant", "content": content})
            doc = _extract_json(content)
            if doc is not None:
                members, fid = _clean_members(doc)
                if len(members) == 6:
                    rat = doc.get("rationale")
                    return members, fid, (rat.strip() if isinstance(rat, str) else "")
            if attempt == 0:
                self.messages.append({"role": "user", "content":
                                      'Invalid output. Reply with ONLY strict JSON: {"frame_id": ..., "pokemon": [6 members], "rationale": "..."}.'})
        raise BuilderFailed("generation_failed", self.tokens)


THREAT_GRADING_METHOD = "guaranteed-ohko-impact-v1"
THREAT_ORDERING = ["affected_member_count_desc", "usage_rank_asc", "route_count_desc", "opponent_name_asc"]


def grade_matchup_threats(mr: dict, team_size: int = 6) -> dict:
    top_k = int(mr.get("top_k") or BUILDER_TOP_K)
    raw = mr.get("opponents_with_guaranteed_ohko_on_us") or {}
    rows = []
    if isinstance(raw, dict):
        for opponent, raw_routes in raw.items():
            if not isinstance(opponent, str) or not isinstance(raw_routes, list):
                continue
            routes = [{
                "member": str(f["member"]), "move": str(f["move"]), "evidenceId": str(f["evidence_id"]),
                "usageRank": int(f["meta_position"]) if isinstance(f.get("meta_position"), int) else None,
                "opponentVariant": f.get("opponent_variant"),
                "opponentIsModal": bool(f["opponent_is_modal"]) if f.get("opponent_is_modal") is not None else None,
            } for f in raw_routes if isinstance(f, dict) and f.get("member") and f.get("move") and f.get("evidence_id")]
            if not routes:
                continue
            routes.sort(key=lambda r: (r["member"].casefold(), str(r.get("opponentVariant") or ""), r["move"].casefold(), r["evidenceId"]))
            affected = sorted({r["member"] for r in routes}, key=str.casefold)
            ranks = [r["usageRank"] for r in routes if r["usageRank"] is not None]
            variants = {r["opponentVariant"] for r in routes if r["opponentVariant"]}
            grade = "G3" if len(affected) >= 3 else "G2" if len(affected) == 2 else "G1"
            rows.append({
                "opponent": opponent, "grade": grade, "affectedMembers": affected,
                "affectedMemberCount": len(affected), "usageRank": min(ranks) if ranks else None,
                "routeCount": len(routes), "variantCount": len(variants) if variants else 1, "routes": routes,
            })
    rows.sort(key=lambda r: (-r["affectedMemberCount"], r["usageRank"] if r["usageRank"] is not None else 10 ** 9,
                             -r["routeCount"], r["opponent"].casefold()))
    worst = ({
        "opponent": rows[0]["opponent"], "grade": rows[0]["grade"],
        "basis": {"affectedMemberCount": rows[0]["affectedMemberCount"], "teamSize": team_size,
                  "usageRank": rows[0]["usageRank"], "routeCount": rows[0]["routeCount"]},
    } if rows else None)
    return {
        "method": THREAT_GRADING_METHOD, "ordering": THREAT_ORDERING,
        "scope": {"topK": top_k, "teamSize": team_size, "variantBasis": "retained_observed_variants"},
        "worst": worst, "opponents": rows,
    }


def _species_key(name: str) -> str:
    try:
        return _base_of(name)
    except Exception:
        return name


def _draw_frames(skeletons: list[dict], rng: random.Random, seen: list[list[str]], k: int = OFFERED_FRAMES) -> list[dict]:
    shown = [{_species_key(name) for name in team} for team in seen]
    cores = lambda s: {_species_key(c["species"]) for c in (s.get("core_candidates") or [])  # noqa: E731
                       if isinstance(c, dict) and isinstance(c.get("species"), str)}
    rest, drawn = list(skeletons), []
    while rest and len(drawn) < k:
        pool = [s for s in rest if not (cores(s) and any(len(cores(s) & t) >= len(cores(s)) - 1 for t in shown))] or rest
        if drawn:
            shared = {id(s): max(len(cores(s) & cores(o)) for o in drawn) for s in pool}
            least = min(shared.values())
            pool = [s for s in pool if shared[id(s)] == least]
        pick = rng.choices(pool, weights=[float((s.get("prevalence") or {}).get("count") or 1) for s in pool])[0]
        drawn.append(pick)
        rest.remove(pick)
    return drawn + rest


def _nearest(members: list[dict], teams: list[list[str]]) -> list[str]:
    forms = {_form_of(m) for m in members}
    return max((list(dict.fromkeys(f for f in team if f in forms)) for team in teams), key=len, default=[])


def _close_to(members: list[dict], teams: list[list[str]]) -> bool:
    return len(_nearest(members, teams)) >= 5


def shown_teams(raw: Any) -> list[list[str]] | None:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > SEEN_TEAMS:
        return None
    teams: list[list[dict]] = []
    for team in raw:
        if not isinstance(team, list) or len(team) > 6:
            return None
        members = []
        for entry in team:
            entry = {"species": entry} if isinstance(entry, str) else entry
            sp, it = (entry.get("species"), entry.get("item")) if isinstance(entry, dict) else (None, None)
            if not isinstance(sp, str) or len(sp) > 60 or (it is not None and (not isinstance(it, str) or len(it) > 60)):
                return None
            members.append({"species": sp, "item": it})
        teams.append(members)
    names = {m["species"] for t in teams for m in t}
    known = ({r[0] for r in mappers._conn().execute(
        f"select canonical from pokemon where canonical in ({','.join('?' * len(names))})", tuple(names))}
        if names else set())
    return [kept for t in teams if (kept := [_form_of(m) for m in t if m["species"] in known])]


@dataclass
class _Candidate:
    label: str
    members: list[dict]
    frame_id: str | None
    rationale: str
    fixes: list[str]
    repairs: int = 0
    goal_for: str | None = None

    def team_json(self, fmt: str) -> dict:
        return {"schema_version": 1, "format": fmt, "season": None, "rule": None,
                "pokemon": self.members, "provenance": None}

    def content(self) -> str:
        return json.dumps(sorted(json.dumps(m, sort_keys=True) for m in self.members))


_BEAT_CUE = re.compile(r"针对|对付|应对|克制|打败|击败|打过|打赢|赢过|制衡|防住|counter|beat|against|handle|answer|"
                       r"\bvs\.?|に勝|対策|倒(?:す|し|せ)|メタ", re.IGNORECASE)
_WITH_CUE = re.compile(r"围绕|带上|带|使用|用|核心|主轴|搭配|配合|around|with|using|built|core|軸|入り|使(?:う|い|っ)", re.IGNORECASE)
_BEAT_AFTER = re.compile(r"^\s*(?:に勝|に負けな|対策|を倒|に強|メタ|を止め)")
_WITH_AFTER = re.compile(r"^\s*(?:軸|入り|を使|と組|を入れ|を中心)")
_JOIN = re.compile(r"^\s*(?:和|与|跟|及|或|、|,|，|/|and|or|や|と|、)\s*$", re.IGNORECASE)


def _goal_facts(form: BuilderForm, projection_dir: Path | None) -> tuple[dict | None, list[dict]]:
    text = form.goal.strip()[:GOAL_MAX_CHARS]
    if not text:
        return None, []
    from ..team_assist import _fold, _pokemon_names
    from . import qa, qa_facts, qa_matchups
    pattern, names = _pokemon_names()
    mentions: list[dict] = []
    end, prev = 0, None
    found = list(pattern.finditer(_fold(text)))
    for idx, m in enumerate(found):
        canonical, identity = names[m.group(0)]
        seg = text[end:m.start()]
        prev = "beat" if _BEAT_CUE.search(seg) else "include" if _WITH_CUE.search(seg) else (prev if _JOIN.match(seg) else None)
        if prev is None:
            after = text[m.end():found[idx + 1].start() if idx + 1 < len(found) else len(text)]
            prev = "beat" if _BEAT_AFTER.match(after) else "include" if _WITH_AFTER.match(after) else None
        end = m.end()
        if len(mentions) < GOAL_TARGETS and all(x["pokemon"] != canonical for x in mentions):
            mentions.append({"mention": text[m.start():m.end()], "pokemon": canonical, "identity": identity, "intent": prev})
    for entry in mentions:
        try:
            doc = qa_matchups.read_counters(projection_dir, form.format, entry["pokemon"], BUILDER_TOP_K)
        except ValueError:
            doc = {"error": "unreadable"}
        if not doc.get("error"):
            entry["answeredBy"] = qa_matchups.conclusions(doc)[:5]
            entry["_answers"] = [{k: r.get(k) for k in ("name", "item", "ability", "grade")} for r in doc["rows"]]
    out: dict[str, Any] = {"text": text, "mentions": [{k: v for k, v in m.items() if k not in ("identity", "_answers")} for m in mentions]}
    if qa._HIGH_END.search(text):
        ranking = qa_facts._projection_json(projection_dir, f"meta/top_ranking_{form.format}_high.json")
        if ranking and ranking.get("rows"):
            out["highLevelUsage"] = {"sample": ranking.get("sample"), "composition": ranking.get("composition"),
                                     "top": [{"name": r.get("name"), "share": r.get("share")} for r in ranking["rows"][:12]]}
    return out, mentions


def _holes(cand: dict) -> dict[str, dict]:
    cov = ((cand.get("matchup_risk") or {}).get("check_coverage") or {}) if isinstance(cand, dict) else {}
    return {str(h["opponent"]): {"grade": (h.get("observed_floor") or {}).get("grade"), "usageRank": h.get("usage_rank")}
            for h in cov.get("holes") or [] if isinstance(h, dict) and h.get("opponent")}


def _comparison(slate_out: dict, delivered: list[tuple[int, _Candidate]]) -> dict:
    slated = slate_out.get("candidates") or []
    holes = {cand.label: _holes(slated[i] if i < len(slated) else {}) for i, cand in delivered}
    rows = []
    for opp in sorted({o for h in holes.values() for o in h}):
        floors = {lbl: (h.get(opp) or {}).get("grade") for lbl, h in holes.items()}
        if len(set(floors.values())) > 1:
            rank = next((h[opp]["usageRank"] for h in holes.values() if opp in h), None)
            rows.append({"opponent": opp, "usageRank": rank, "floors": floors})
    rows.sort(key=lambda r: (r["usageRank"] if isinstance(r["usageRank"], int) else 10 ** 6, r["opponent"]))
    return {"labels": [c.label for _i, c in delivered], "teamFloorDifferences": rows,
            "holeCounts": {lbl: len(h) for lbl, h in holes.items()}, "topK": BUILDER_TOP_K}


def _goal_floors(mentions: list[dict], slate_out: dict, delivered: list[tuple[int, _Candidate]], battery: set[str]) -> list[dict]:
    slated = slate_out.get("candidates") or []
    out = []
    for m in mentions:
        opp = next((n for n in (m["pokemon"], m["identity"]) if n in battery), None)
        entry: dict[str, Any] = {"pokemon": m["pokemon"], "inBattery": opp is not None, "intent": m.get("intent")}
        if "_answers" in m:
            entry["answerable"] = bool(m["_answers"])
        if opp:
            entry["floors"] = {c.label: (_holes(slated[i] if i < len(slated) else {}).get(opp) or {}).get("grade")
                               for i, c in delivered}
        out.append(entry)
    return out


def _prepare(pool: Any, form: BuilderForm, progress: Callable[..., None], deadline: float,
             rng: random.Random | None = None) -> tuple[dict, list[str], dict, list[dict], dict]:
    ctx, assumptions = make_context(form)
    progress("context", "running", None)
    progress("context", "done", {"safeDefaults": len(assumptions), "conflicts": 0})
    progress("frame", "running", None)
    frame_out = _op_result(_team_session(pool, [{"op": "frame", "format": form.format, "context": ctx}], deadline)[0])
    skeletons = [s for s in (frame_out.get("skeletons") or []) if isinstance(s, dict)]
    if not skeletons:
        raise BuilderFailed("no_frame")
    if rng is not None and len(skeletons) > 1:
        skeletons = _draw_frames(skeletons, rng, form.seen)
    core_names = list(dict.fromkeys(
        c["species"] for sk in skeletons for c in (sk.get("core_candidates") or [])
        if isinstance(c, dict) and isinstance(c.get("species"), str) and c["species"]))
    progress("frame", "done", {"skeletons": len(skeletons), "coreSpecies": core_names[:8]},
             {"skeletons": [strip_provenance(prune(sk, **PRUNE_SKELETON)) for sk in skeletons[:6]]})
    progress("ground", "running", None)
    grounding = _ground(pool, form, skeletons, deadline)
    progress("ground", "done", {
        "detailSpecies": list(grounding["usage_details"].keys()),
        "megaOptions": [str(o.get("species")) for o in grounding["mega_options"]],
    }, strip_provenance({
        "usageDetails": grounding["usage_details"], "megaOptions": grounding["mega_options"],
        **({"anchorDexFacts": grounding["anchor_dex_facts"]} if grounding.get("anchor_dex_facts") else {}),
    }))
    return ctx, assumptions, frame_out, skeletons, grounding


def preview(pool: Any, form: BuilderForm, progress: Callable[..., None]) -> dict:
    deadline = time.monotonic() + BUILDER_DEADLINE_SECONDS
    _ctx, _assumptions, _frame_out, skeletons, grounding = _prepare(pool, form, progress, deadline)
    tier = {"anchor": "anchor", "core-partner": "core", "recurring-partner": "partner"}
    out = []
    for sk in skeletons[:3]:
        core = [{"species": c["species"], "tier": tier.get(c.get("role"), "partner")}
                for c in (sk.get("core_candidates") or []) if isinstance(c, dict) and isinstance(c.get("species"), str)]
        if core:
            open_slots = (sk.get("flex_slots") or {}).get("open_count", 6 - len(core))
            out.append({"core": core, "openSlots": max(0, int(open_slots))})
    if not out:
        raise BuilderFailed("no_frame")
    return {"skeletons": out, "candidates": list(grounding["usage_details"].keys()),
            "megaOptions": [str(o.get("species")) for o in grounding["mega_options"] if o.get("species")]}


def build(pool: Any, provider: LlmProvider, form: BuilderForm, progress: Callable[..., None],
          projection_dir: Path | None = None, explain_provider: LlmProvider | None = None) -> dict:
    deadline = time.monotonic() + BUILDER_DEADLINE_SECONDS
    seed = form.seed if form.seed is not None else secrets.randbits(32)
    ctx, assumptions, frame_out, skeletons, grounding = _prepare(pool, form, progress, deadline, random.Random(seed))
    assumptions = list(assumptions)
    goal_doc, mentions = _goal_facts(form, projection_dir)
    offered = skeletons[:OFFERED_FRAMES]
    frame_for = {lbl: offered[i].get("frame_id") for i, lbl in enumerate(CANDIDATE_LABELS)
                 if i < len(offered) and offered[i].get("frame_id")}
    seen = [list(t) for t in form.seen[:SEEN_TEAMS]]
    room = not form.owned or len(form.owned) >= 8
    if len(skeletons) > 1:
        assumptions.append("drawn_frames")
    if seen:
        assumptions.append("varied_from_seen")
    reasks = 0
    on_frame = lambda lbl: f" Build on frame_id {frame_for[lbl]} unless hard constraints rule it out." if lbl in frame_for else ""  # noqa: E731

    progress("generate", "running", None)
    assembler = _Assembler(explain_provider or provider, deadline, thinking=explain_provider is not None)
    known_ids = {s.get("frame_id") for s in skeletons}
    model_sk = lambda s: {k: v for k, v in s.items() if k not in ("fallback", "confidence_reason")} if s.get("fallback") else s  # noqa: E731
    payload: dict[str, Any] = {
        "constraints": ctx, "skeletons": [prune(model_sk(s), **PRUNE_SKELETON) for s in offered],
        "usage_details": grounding["usage_details"], "mega_options": grounding["mega_options"],
        "mega_registration": _registration_guidance(ctx, offered), "output_language": form.lang,
        "instruction": "Assemble candidate A: ONE team for these constraints." + on_frame("A"),
    }
    if seen:
        payload["already_shown"] = seen
    if grounding.get("anchor_dex_facts"):
        payload["anchor_dex_facts"] = grounding["anchor_dex_facts"]
    if goal_doc:
        payload["goal"] = goal_doc

    cands: list[_Candidate] = []

    def settle(c: _Candidate) -> None:
        canonicalize_members(pool, c.members, deadline)
        c.fixes = sanitize_members(pool, c.members, deadline) + _meet_mega_posture(c.members, ctx, grounding["mega_options"])

    def vary(c: _Candidate) -> _Candidate:
        nonlocal reasks
        earlier = [[_form_of(m) for m in o.members] for o in cands if o is not c] + seen
        if not room or not _close_to(c.members, earlier):
            return c
        reasks += 1
        shared = [f for f in _nearest(c.members, earlier) if f != form.anchor]
        try:
            members, fid, rat = assembler.ask({"candidate": c.label, "instruction": (
                f"Candidate {c.label} shares {', '.join(shared)} with an earlier/shown team. Replace at least two of "
                f"{', '.join(shared)} with other grounded members in the same strict JSON shape.")})
        except BuilderFailed:
            return c
        varied = _Candidate(c.label, members, fid, rat, [])
        settle(varied)
        return c if len(_nearest(varied.members, earlier)) > len(_nearest(c.members, earlier)) else varied

    members, fid, rat = assembler.ask(payload)
    cands.append(_Candidate("A", members, fid, rat, []))
    settle(cands[0])
    cands[0] = vary(cands[0])
    for lbl in CANDIDATE_LABELS[1:max(1, min(form.candidates, len(CANDIDATE_LABELS)))]:
        try:
            members, fid, rat = assembler.ask({"instruction": (
                f"Assemble candidate {lbl}: a DIFFERENT team with at least two members differing from earlier candidates."
                + on_frame(lbl) + " Same strict JSON shape.")})
        except BuilderFailed:
            break
        cand = _Candidate(lbl, members, fid, rat, [])
        settle(cand)
        cand = vary(cand)
        if all(cand.content() != o.content() for o in cands):
            cands.append(cand)

    def report_generate() -> None:
        fixes = [f"{c.label}: {f}" for c in cands for f in c.fixes]
        progress("generate", "done", {"team": [m["species"] for m in cands[0].members], "candidates": len(cands),
                                      **({"fixes": fixes} if fixes else {})},
                 {"candidates": [{"label": c.label, "team": c.members} for c in cands], **({"fixes": fixes} if fixes else {})})

    report_generate()
    battery: set[str] = set()
    if mentions:
        try:
            rk = pool.request_json("meta", ["ranking", "--format", form.format, "--limit", str(BUILDER_TOP_K), "--output", "json"],
                                   timeout=min(30.0, max(1.0, deadline - time.monotonic())))
            battery = {str(r.get("pokemon_en") or r.get("name")) for r in (rk or {}).get("rows") or []
                       if isinstance(r, dict) and (r.get("pokemon_en") or r.get("name"))}
        except Exception:
            battery = set()

    while True:
        bindings = []
        for c in cands:
            if c.frame_id not in known_ids:
                c.frame_id = skeletons[0].get("frame_id")
            core_sp = {cc.get("species") for s in skeletons if s.get("frame_id") == c.frame_id for cc in (s.get("core_candidates") or [])}
            bindings.append({"frame_id": c.frame_id, "off_meta": [], "off_meta_build": False,
                             "deviations": [{"species": m["species"], "reason": "usage fill"} for m in c.members if m["species"] not in core_sp]})
        slate_doc = {"context": ctx, "teams": [c.team_json(form.format) for c in cands], "frame_bindings": bindings}
        progress("evaluate", "running", None)
        slate_out = _op_result(_team_session(pool, [{"op": "slate-evaluate", "file": slate_doc, "top_k": BUILDER_TOP_K, "frame_output": frame_out}], deadline)[0])
        slated_list = slate_out.get("candidates") or []
        survivors_set = set(slate_out.get("survivors") or [])
        failing: dict[int, dict] = {}
        for i, c in enumerate(cands):
            sc = slated_list[i] if i < len(slated_list) and isinstance(slated_list[i], dict) else {}
            leg = sc.get("legality") or {}
            if i not in survivors_set or leg.get("status") != "valid":
                elim = sc.get("eliminated") if isinstance(sc.get("eliminated"), dict) else {}
                failing[i] = {"legality_errors": leg.get("errors") or [], "legality_status": leg.get("status"),
                              "funnel_reasons": [str(r) for r in (elim.get("reasons") or []) if r],
                              "constraint_satisfaction": sc.get("constraint_satisfaction"),
                              "mega_registration": sc.get("mega_registration_assessment")}
        mega_slate = slate_out.get("mega_registration_slate") or {}
        if mega_slate.get("status") == "missing_modal_lane":
            lane = next((i for i in (mega_slate.get("assessed_survivors") or list(survivors_set))
                         if isinstance(i, int) and i < len(cands) and cands[i].repairs == 0), None)
            if lane is not None:
                failing[lane] = {**(failing.get(lane) or {}),
                                 "mega_registration": (slated_list[lane] if lane < len(slated_list) else {}).get("mega_registration_assessment"),
                                 "mega_registration_slate": mega_slate}
        repairable = [i for i in failing if cands[i].repairs == 0]
        if repairable:
            for i in repairable:
                c = cands[i]
                c.repairs += 1
                c.members, c.frame_id, c.rationale = assembler.ask({
                    "candidate": c.label, "problems": prune(failing[i], **PRUNE_PROBLEMS),
                    "instruction": f"Candidate {c.label} FAILED deterministic validation. Fix every listed problem and return candidate {c.label} in strict JSON."})
                settle(c)
            report_generate()
            continue
        survivors = [i for i in range(len(cands)) if i not in failing]
        if not survivors or mega_slate.get("status") == "missing_modal_lane":
            raise BuilderFailed("generation_failed", assembler.tokens)
        break

    progress("evaluate", "done", {
        "legality": "valid", "candidates": len(survivors),
        "megaCount": int(((slated_list[survivors[0]] if survivors[0] < len(slated_list) else {}).get("mega_plan") or {}).get("registered_mega_count") or 0),
    })
    progress("audit", "running", None)
    progress("audit", "done", None, {"checked": {"candidates": len(survivors)}, "violations": []})

    delivered = [(i, cands[i]) for i in survivors]
    candidate_assumptions = assumptions + ["compared_candidates" if len(delivered) > 1 else "single_candidate"]
    goal_floors = _goal_floors(mentions, slate_out, delivered, battery) if mentions else []
    comparison = _comparison(slate_out, delivered) if len(delivered) > 1 else None
    results = []
    for idx, cand in delivered:
        sc = slated_list[idx] if idx < len(slated_list) and isinstance(slated_list[idx], dict) else {}
        leg = sc.get("legality") or {}
        mr = sc.get("matchup_risk") if isinstance(sc.get("matchup_risk"), dict) else {}
        assessment = grade_matchup_threats(mr, team_size=len([m for m in cand.members if m.get("species")]))
        threat_rows = [{"opponent": row["opponent"], "member": r["member"], "move": r["move"]}
                       for row in assessment["opponents"] for r in row["routes"]]
        worst = ({"opponent": assessment["opponents"][0]["opponent"],
                  "member": assessment["opponents"][0]["routes"][0]["member"],
                  "move": assessment["opponents"][0]["routes"][0]["move"]} if assessment["worst"] else None)
        cleaned = _clean_rationale(prose_gate.untranslate(cand.rationale), form.lang, known_ids) if cand.rationale else ""
        results.append({
            "label": cand.label, "team": cand.team_json(form.format),
            "legality": {"status": str(leg.get("status") or "valid"), "confidence": leg.get("confidence")},
            "worstMatchup": worst, "threats": threat_rows[:5], "matchupThreats": assessment,
            "megaCount": int((sc.get("mega_plan") or {}).get("registered_mega_count") or 0),
            "repaired": cand.repairs > 0,
            **({"rationale": cleaned} if cleaned else {}),
            **({"goalFor": cand.goal_for} if cand.goal_for else {}),
        })
    first = results[0]
    goal_out = {"text": goal_doc["text"], "floors": goal_floors} if goal_doc else None
    return {
        **{k: first[k] for k in ("team", "legality", "worstMatchup", "threats", "matchupThreats", "megaCount")},
        **({"rationale": first["rationale"]} if first.get("rationale") else {}),
        **({"candidates": results} if len(results) > 1 else {}),
        **({"comparison": comparison} if comparison else {}),
        **({"goal": goal_out} if goal_out else {}),
        "droppedCandidates": len(cands) - len(results),
        "audit": {"pass": True, "checked": {"candidates": len(results)}},
        "checkpointDecisions": 0,
        "assumptions": candidate_assumptions,
        "slateTopK": BUILDER_TOP_K,
        "repaired": any(c.repairs for _i, c in delivered),
        "tokens": assembler.tokens,
        **assembler.metrics,
        "variation": {"seed": seed, "frames": {c.label: c.frame_id for _i, c in delivered},
                      "drawn": [s.get("frame_id") for s in offered], "reasks": reasks},
    }
