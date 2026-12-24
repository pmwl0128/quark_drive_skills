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

import hashlib
import json
import os
import random
import re
import secrets
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .. import mappers
from ..paths import META_DATA, SKILLS_ROOT
from . import prose_gate
from .provider import ChatResult, LlmProvider, LlmUnavailable
from .qa import _drop_name_glosses, _scrub_internal_tokens, prune, spread_from_sps

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
# Only the unified `legacy` orchestration is currently implemented (with R0-3/R0-4 fixes already
# built in); fetch deduplication is controlled independently via `PCUI_BUILDER_DEDUP_FETCH`.
BUILDER_PIPELINES = ("legacy",)


def resolve_builder_pipeline(
    pipeline: str | None = None,
    dedup_fetch: bool | None = None,
) -> dict[str, Any]:
    """Pin builder feature switches once at job acceptance.

    Defaults preserve the baseline control path (`mode="legacy"`, `dedupFetch=False`).
    `PCUI_BUILDER_DEDUP_FETCH=1` enables single-fetch `meta ranking` reuse independently without
    pretending to be a separate multi-round LLM orchestration (`v2` is intentionally not
    fabricated prior to R2 four-tier live receipts).
    """
    raw_mode = (pipeline if pipeline is not None else os.environ.get("PCUI_BUILDER_PIPELINE", "legacy")).strip().lower()
    mode = raw_mode if raw_mode in BUILDER_PIPELINES else "legacy"
    if dedup_fetch is not None:
        dedup = bool(dedup_fetch)
    else:
        raw_dedup = os.environ.get("PCUI_BUILDER_DEDUP_FETCH", "").strip().lower()
        if raw_dedup in _TRUTHY:
            dedup = True
        elif raw_dedup in _FALSY:
            dedup = False
        else:
            dedup = False
    return {"mode": mode, "dedupFetch": dedup}


def _builder_data_generation() -> str | None:
    """Fast stat-only digest across mutable skill data & engine files used during a build
    (covers meta, dex, team partitions/caches/top_meta + env overrides, and vendored NCP JS)."""
    team_data = SKILLS_ROOT / "pokemon-champions-team" / "data"
    teams_dir = Path(os.environ["CHAMP_TEAM_DATA"]) if os.environ.get("CHAMP_TEAM_DATA") else (team_data / "teams")
    oppcache_dir = Path(os.environ["CHAMP_OPPCACHE"]) if os.environ.get("CHAMP_OPPCACHE") else (team_data / "opponent_cache")
    topmeta_dir = Path(os.environ["CHAMP_TOPMETA"]) if os.environ.get("CHAMP_TOPMETA") else (team_data / "top_meta")
    ncp_scripts = SKILLS_ROOT / "ncp-damage-calculator" / "scripts"
    scan_specs = (
        ("meta", META_DATA, (".json",)),
        ("dex", SKILLS_ROOT / "pokemon-champions-dex" / "data", (".sqlite", ".json")),
        ("teams", teams_dir, (".json", ".jsonl")),
        ("oppcache", oppcache_dir, (".json",)),
        ("topmeta", topmeta_dir, (".json",)),
        ("ncp", ncp_scripts, (".js",)),
        ("ncp_res", ncp_scripts / "script_res", (".js",)),
    )
    parts: list[str] = []
    for label, d, suffixes in scan_specs:
        if not d.is_dir():
            continue
        try:
            for p in sorted(d.iterdir(), key=lambda x: x.name):
                if not p.is_file() or p.name.endswith(("-wal", "-shm", "-journal")):
                    continue
                if p.suffix not in suffixes:
                    continue
                st = p.stat()
                parts.append(f"{label}/{p.name}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            continue
    if not parts:
        return None
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def pinned_snapshot_identity() -> dict[str, Any]:
    """Read-only snapshot pin (season/rule/asOf/dataGeneration) captured once when a build job starts."""
    try:
        current = json.loads((META_DATA / "current.json").read_text(encoding="utf-8"))
        cur = current.get("current") if isinstance(current, dict) else {}
        season = cur.get("season") if isinstance(cur, dict) else None
        rule = cur.get("rule") if isinstance(cur, dict) else None
        as_of = ((current.get("seasons") or {}).get(season, {}).get("updated_at") or "")[:10] if season else None
        gen = _builder_data_generation()
        return {
            "season": season,
            "rule": rule,
            **({"asOf": as_of} if as_of else {}),
            **({"dataGeneration": gen} if gen else {}),
        }
    except Exception:
        return {"season": None, "rule": None}


def _snapshot_is_valid(pinned: Any) -> bool:
    return (
        isinstance(pinned, dict)
        and bool(pinned.get("season"))
        and bool(pinned.get("rule"))
        and bool(pinned.get("dataGeneration"))
    )


def _assert_snapshot_unchanged(pinned: dict[str, Any] | None) -> None:
    """Fail closed if the underlying skill data snapshot was unavailable at acceptance OR drifted /
    became unreadable mid-build so candidates are never assembled and delivered without a verified
    single snapshot."""
    if not _snapshot_is_valid(pinned):
        raise BuilderFailed("snapshot_unavailable")
    assert isinstance(pinned, dict)
    live = pinned_snapshot_identity()
    if live.get("season") != pinned.get("season"):
        raise BuilderFailed("snapshot_changed")
    if live.get("rule") != pinned.get("rule"):
        raise BuilderFailed("snapshot_changed")
    if live.get("dataGeneration") != pinned.get("dataGeneration"):
        raise BuilderFailed("snapshot_changed")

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
_CHOICE_ITEMS = {"Choice Scarf", "Choice Band", "Choice Specs"}
_NEGATIVE_SPEED_NATURES = {"Brave", "Relaxed", "Quiet", "Sassy"}
_CHOICE_UNSAFE_MOVES_FALLBACK = {
    "Protect", "Detect", "Spiky Shield", "King's Shield", "Baneful Bunker", "Silk Trap",
    "Burning Bulwark", "Obstruct", "Endure", "Substitute", "Trick Room", "Tailwind",
    "Fake Out", "Follow Me", "Rage Powder", "Wide Guard", "Quick Guard", "Helping Hand",
    "Will-O-Wisp", "Thunder Wave", "Spore", "Sleep Powder", "Swords Dance", "Nasty Plot",
    "Calm Mind", "Bulk Up", "Dragon Dance", "Quiver Dance", "Shell Smash", "Recover",
    "Roost", "Soft-Boiled", "Moonlight", "Synthesis", "Morning Sun", "Parting Shot",
    "Taunt", "Encore", "Disable", "Perish Song", "Stealth Rock", "Spikes", "Toxic Spikes",
    "Defog", "Wish", "Yawn",
}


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
    """Invoke `team.py session --spec -` with inline JSON over stdin (zero temp files, R0-2)."""
    rem = deadline - time.monotonic()
    if rem <= 5:
        raise BuilderFailed("deadline")
    doc = pool.request_json(
        "team", ["session", "--spec", "-"],
        json.dumps(ops, ensure_ascii=False, separators=(",", ":")),
        timeout=min(BUILDER_TEAM_TIMEOUT, rem),
    )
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


def _ground(pool: Any, form: BuilderForm, skeletons: list[dict], deadline: float,
            *, dedup_fetch: bool = False) -> dict:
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
    rank_limit = max(20, BUILDER_TOP_K) if dedup_fetch else 20
    cached_ranking_rows: list[dict[str, Any]] | None = None
    try:
        rank = pool.request_json("meta", ["ranking", "--format", form.format, "--limit", str(rank_limit), "--output", "json"],
                                 timeout=min(30.0, rem()))
        if dedup_fetch and isinstance(rank, dict) and isinstance(rank.get("rows"), list):
            cached_ranking_rows = [r for r in rank["rows"] if isinstance(r, dict)]
        # Slice to top-20 BEFORE calling `map_ranking` so rank 21..30 rows neither incur extra
        # dex lookups nor trigger a `MappingError` that would clear top-20 grounding (P1-6).
        rank_top20 = (
            {**rank, "rows": list(rank["rows"])[:20]}
            if isinstance(rank, dict) and isinstance(rank.get("rows"), list)
            else rank
        )
        top = [r["name"] for r in mappers.map_ranking(rank_top20).get("rows", [])[:20] if isinstance(r, dict) and r.get("name")]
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
    batch_names = list(dict.fromkeys(detail_names[:MAX_DETAIL_SPECIES]))
    details: dict[str, Any] = {}
    if batch_names:
        try:
            raw_batch = pool.request_json(
                "meta", ["detail", "--format", form.format, "--pokemon", *batch_names, "--output", "json"],
                timeout=min(30.0, rem()),
            )
        except Exception:
            raw_batch = []
        entries = [raw_batch] if isinstance(raw_batch, dict) else (raw_batch if isinstance(raw_batch, list) else [])
        for req_name, doc in zip(batch_names, entries):
            if not isinstance(doc, dict) or doc.get("error") or doc.get("ok") is False:
                continue
            try:
                mapped = mappers.map_detail(doc)
                key = str(mapped.get("name") or req_name)
                details[key] = prune(_detail_for_model(mapped), **PRUNE_DETAIL)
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
    return {
        "usage_details": details,
        "mega_options": mega_options,
        "anchor_dex_facts": anchor_facts,
        "_ranking_rows": cached_ranking_rows,
    }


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
- Honor hard constraints: locked (exact form), avoid, exclude_tactics, owned/owned_only, explicit mega_posture (none/single/multi), wants, and already_shown. `frame_id` MUST match one of the input skeleton ids; under `mega_posture: "environment"`, `mega_registration` distributions and repset clusters are observed reference, not legality rules.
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


def _move_categories(moves: list[str]) -> dict[str, str]:
    clean = sorted({m for m in moves if isinstance(m, str) and m})
    if not clean:
        return {}
    try:
        conn = mappers._conn()
        rows = conn.execute(
            f"select canonical, category from moves where canonical in ({','.join('?' * len(clean))})",
            tuple(clean),
        ).fetchall()
        return {str(r[0]): str(r[1]) for r in rows if r[0] and r[1]}
    except Exception:
        return {}


def _filler_allowed(item: str, member: dict, ctx: dict | None, move_cats: dict[str, str]) -> bool:
    """Reject automatic filler items that clash with moves, speed intent, or avoided items (R0-3)."""
    avoid_items = set((ctx or {}).get("avoid_items") or [])
    if item in avoid_items:
        return False
    moves = [m for m in (member.get("moves") or []) if isinstance(m, str) and m]
    has_status = any(
        move_cats.get(mv) == "Status" or (mv not in move_cats and mv in _CHOICE_UNSAFE_MOVES_FALLBACK)
        for mv in moves
    )
    if item in _CHOICE_ITEMS:
        if has_status or "Fake Out" in moves:
            return False
        if item == "Choice Scarf":
            wants = set((ctx or {}).get("wants") or [])
            if "trickroom" in wants or "Trick Room" in moves:
                return False
            if member.get("nature") in _NEGATIVE_SPEED_NATURES:
                return False
    if item == "Assault Vest" and has_status:
        return False
    return True


def _pick_safe_filler(fillers: list[str], taken: set[str], member: dict,
                      ctx: dict | None, move_cats: dict[str, str]) -> str | None:
    return next((it for it in fillers if it not in taken and _filler_allowed(it, member, ctx, move_cats)), None)


def _meet_mega_posture(members: list[dict], ctx: dict, mega_options: list[dict]) -> list[str]:
    if ctx.get("mega_posture") != "single":
        return []
    stones = {o.get("item") for o in mega_options if o.get("item")}
    if any(m.get("item") in stones or str(m.get("species") or "").startswith("Mega ") for m in members):
        return []
    locked = set(ctx.get("locked") or [])
    avoid_items = set(ctx.get("avoid_items") or [])
    held = {m.get("item") for m in members if m.get("item")}
    for opt in mega_options:
        stone = opt.get("item")
        if not stone or stone in held or stone in avoid_items:
            continue
        base = _base_of(str(opt.get("species") or ""))
        if base in locked and not base.startswith("Mega "):
            continue  # never turn an explicitly locked ordinary form into a Mega
        member = next((m for m in members if m.get("species") == base), None)
        if member is not None:
            fix = f"{member['species']}: item {member.get('item')} -> {stone} (the owned pool's one Mega is registered)"
            member["item"] = stone
            return [fix]
    return []


def sanitize_members(pool: Any, members: list[dict], deadline: float,
                     ctx: dict | None = None) -> list[str]:
    fixes: list[str] = []
    # Fetch both registered species and resolved battle forms (e.g. Salamence + Salamencite ->
    # Mega Salamence) so base+stone Mega abilities stay legal, matching validate_team.py (R0 audit #09).
    species_query: set[str] = set()
    for m in members:
        sp = m.get("species")
        if sp:
            species_query.add(sp)
            fm = _form_of(m)
            if fm and fm != sp:
                species_query.add(fm)
    species = sorted(species_query)
    facts: dict[str, dict] = {}
    try:
        doc = pool.request_json("dex", ["batch", "pokemon", *species[:24], "--format", "json"],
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
    move_cats = _move_categories([mv for m in members for mv in (m.get("moves") or [])])
    held = {m["item"] for m in members if m.get("item")}
    for m in members:
        f = facts.get(m.get("species") or "")
        if not f:
            continue
        legal_ab = [a for a in (f.get("abilities") or []) if a]
        battle_form = _form_of(m)
        if battle_form and battle_form != m.get("species"):
            mf = facts.get(battle_form) or {}
            for a in mf.get("abilities") or []:
                if a and a not in legal_ab:
                    legal_ab.append(a)
        if legal_ab and m.get("ability") not in legal_ab:
            fixes.append(f"{m['species']}: ability {m.get('ability')} -> {legal_ab[0]} (not a legal ability)")
            m["ability"] = legal_ab[0]
        learnset = set(f.get("moves") or [])
        if learnset and m.get("moves"):
            legal_mv = [mv for mv in m["moves"] if mv in learnset]
            if legal_mv and len(legal_mv) < len(m["moves"]):
                dropped = [mv for mv in m["moves"] if mv not in learnset]
                fixes.append(f"{m['species']}: moves {', '.join(dropped)} dropped (not in its Champions learnset)")
                m["moves"] = legal_mv
        req = f.get("required_item")
        fillers = _OFFENSIVE_FILLERS if _is_offensive(m) else _DEFENSIVE_FILLERS
        if req and m.get("item") != req:
            fixes.append(f"{m['species']}: item {m.get('item')} -> {req} (Mega stone required)")
            held.discard(m.get("item") or "")
            m["item"] = req
            held.add(req)
        elif m.get("item") and m["item"] not in legal_items:
            bad = m["item"]
            pick = _pick_safe_filler(fillers, held, m, ctx, move_cats)
            if pick:
                fixes.append(f"{m['species']}: item {bad} -> {pick} (not in the Champions item pool)")
                held.discard(bad)
                m["item"] = pick
                held.add(pick)
    req_stones = {f.get("required_item") for f in facts.values() if f.get("required_item")}

    def own_stone(m: dict) -> str | None:
        own = (facts.get(m.get("species") or "") or {}).get("required_item")
        if own and m.get("item") == own:
            return str(own)
        bf = _form_of(m)
        if bf and bf != m.get("species"):
            mega_own = (facts.get(bf) or {}).get("required_item")
            if mega_own and m.get("item") == mega_own:
                return str(mega_own)
        return None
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
        pick = _pick_safe_filler(fillers, taken, m, ctx, move_cats)
        if pick:
            why = "Mega stone of another species" if it in req_stones else "Item Clause duplicate"
            fixes.append(f"{m['species']}: item {it} -> {pick} ({why})")
            m["item"] = pick
            taken.add(pick)
    return fixes


_FRAME_WORD = {"zh": "参考骨架", "ja": "参考骨格", "en": "the reference frame"}
_EV_ALLOCATION = (
    (re.compile(r"(\d+)\s*(?:[点點]\s*)?努力[值値]"), r"\1 SP"),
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
        self.metrics = {"promptTokens": 0, "completionTokens": 0, "cacheHitTokens": 0,
                        "llmCalls": 0, "usageKnown": True, "model": str(getattr(provider, "model", "") or "")}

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
            if not getattr(res, "usage_known", True):
                self.metrics["usageKnown"] = False
            if getattr(res, "model", None):
                self.metrics["model"] = str(res.model)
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
    skipped = str(mr.get("skipped") or "").strip() if isinstance(mr, dict) else ""
    top_k = int(mr.get("top_k") or BUILDER_TOP_K) if isinstance(mr, dict) else BUILDER_TOP_K
    if skipped:
        return {
            "method": THREAT_GRADING_METHOD, "ordering": THREAT_ORDERING,
            "scope": {"topK": top_k, "teamSize": team_size, "variantBasis": "retained_observed_variants"},
            "worst": None, "opponents": [], "skipped": skipped,
        }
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
    original_members: list[dict] = field(default_factory=list)

    def team_json(self, fmt: str) -> dict:
        return {"schema_version": 1, "format": fmt, "season": None, "rule": None,
                "pokemon": self.members, "provenance": None}

    def content(self) -> str:
        """Order- and move-order-insensitive canonical fingerprint of the six member sets."""
        canonical = []
        for m in self.members:
            canonical.append(json.dumps({
                "species": _form_of(m),
                "item": m.get("item"),
                "ability": m.get("ability"),
                "nature": m.get("nature"),
                "moves": sorted(mv for mv in (m.get("moves") or []) if isinstance(mv, str)),
                "spread": {k: int((m.get("spread") or {}).get(k) or 0) for k in _SP_KEYS},
            }, sort_keys=True, ensure_ascii=False))
        return json.dumps(sorted(canonical), ensure_ascii=False)


_BEAT_CUE = re.compile(r"针对|針對|对付|對付|应对|應對|克制|剋制|打败|打敗|击败|擊敗|打过|打過|打赢|打贏|赢过|贏過|制衡|防住|counter|beat|against|handle|answer|"
                       r"\bvs\.?|に勝|対策|倒(?:す|し|せ)|メタ", re.IGNORECASE)
_WITH_CUE = re.compile(r"围绕|圍繞|带上|帶上|带|帶|使用|用|核心|主轴|主軸|搭配|配合|around|with|using|built|core|軸|入り|使(?:う|い|っ)", re.IGNORECASE)
_BEAT_AFTER = re.compile(r"^\s*(?:に勝|に負けな|対策|を倒|に強|メタ|を止め)")
_WITH_AFTER = re.compile(r"^\s*(?:軸|入り|を使|と組|を入れ|を中心)")
_JOIN = re.compile(r"^\s*(?:和|与|與|跟|及|或|、|,|，|/|and|or|や|と|、)\s*$", re.IGNORECASE)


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


def _opponent_floors(cand: dict) -> tuple[dict[str, dict], bool]:
    """Read full per-opponent floors from `by_opponent` when present (preserving C2 vs uncalculated),
    falling back to `holes` only for legacy stubs that omit `by_opponent`."""
    cov = ((cand.get("matchup_risk") or {}).get("check_coverage") or {}) if isinstance(cand, dict) else {}
    by_opp = cov.get("by_opponent")
    if isinstance(by_opp, list) and by_opp:
        out: dict[str, dict] = {}
        for row in by_opp:
            if not isinstance(row, dict) or not row.get("opponent"):
                continue
            opp = str(row["opponent"])
            complete = row.get("calculation_complete", True)
            grade = (row.get("observed_floor") or {}).get("grade") if complete else None
            out[opp] = {
                "grade": grade,
                "complete": bool(complete),
                "usageRank": row.get("usage_rank"),
            }
        return out, True
    return _holes(cand), False


def _comparison(slate_out: dict, delivered: list[tuple[int, _Candidate]]) -> dict:
    slated = slate_out.get("candidates") or []
    holes = {cand.label: _holes(slated[i] if i < len(slated) else {}) for i, cand in delivered}
    full_map = {cand.label: _opponent_floors(slated[i] if i < len(slated) else {}) for i, cand in delivered}
    has_full = any(has for _m, has in full_map.values())
    rows = []
    if has_full:
        all_opps = sorted({o for m, _has in full_map.values() for o in m})
        for opp in all_opps:
            floors = {lbl: (m.get(opp) or {}).get("grade") for lbl, (m, _has) in full_map.items()}
            if len(set(floors.values())) > 1:
                rank = next((m[opp]["usageRank"] for m, _has in full_map.values()
                             if opp in m and m[opp].get("usageRank") is not None), None)
                rows.append({"opponent": opp, "usageRank": rank, "floors": floors})
    else:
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
    full_map = {c.label: _opponent_floors(slated[i] if i < len(slated) else {}) for i, c in delivered}
    out = []
    for m in mentions:
        opp = next((n for n in (m["pokemon"], m["identity"]) if n in battery), None)
        entry: dict[str, Any] = {"pokemon": m["pokemon"], "inBattery": opp is not None, "intent": m.get("intent")}
        if "_answers" in m:
            entry["answerable"] = bool(m["_answers"])
        if m.get("intent") == "include":
            targets = {m["pokemon"], m["identity"]}
            entry["onTeam"] = {
                c.label: any(
                    (_form_of(mon) in targets or str(mon.get("species") or "") in targets)
                    for mon in c.members
                )
                for _i, c in delivered
            }
        if opp:
            entry["floors"] = {c.label: (full_map[c.label][0].get(opp) or {}).get("grade")
                               for _i, c in delivered}
        out.append(entry)
    return out


def _verify_candidate_constraints(cand: _Candidate, sc: dict, ctx: dict, form: BuilderForm) -> list[str]:
    """Independent post-slate hard-constraint & member-completeness verification (R0-3)."""
    errors: list[str] = []
    if len(cand.members) != 6 or any(not str(m.get("species") or "").strip() for m in cand.members):
        errors.append("team must contain exactly 6 resolved members")
        return errors
    for m in cand.members:
        sp = str(m.get("species") or "")
        moves = [mv for mv in (m.get("moves") or []) if isinstance(mv, str) and mv.strip()]
        if not moves:
            errors.append(f"member missing moves: {sp}")
        if not str(m.get("ability") or "").strip():
            errors.append(f"member missing ability: {sp}")
        if not str(m.get("nature") or "").strip():
            errors.append(f"member missing nature: {sp}")
        spread = m.get("spread") if isinstance(m.get("spread"), dict) else {}
        if sum(int(spread.get(k) or 0) for k in _SP_KEYS) <= 0:
            errors.append(f"member missing SP spread: {sp}")
    actual_forms = {_form_of(m) for m in cand.members}
    raw_species = {str(m.get("species") or "") for m in cand.members}
    base_species = {_species_key(s) for s in raw_species}
    held_items = {str(m.get("item") or "") for m in cand.members if m.get("item")}

    for locked in ctx.get("locked") or []:
        if locked not in actual_forms:
            errors.append(f"locked member missing from final team: {locked}")
    for avoided in ctx.get("avoid") or []:
        if avoided in actual_forms or avoided in raw_species or (not avoided.startswith("Mega ") and avoided in base_species):
            errors.append(f"avoided species present on final team: {avoided}")
    for avoided_item in ctx.get("avoid_items") or []:
        if avoided_item in held_items:
            errors.append(f"avoided item held on final team: {avoided_item}")
    if ctx.get("owned_only") and form.owned:
        allowed_owned = set(form.owned) | set(_mega_forms(list(form.owned), form))
        allowed_bases = {_species_key(s) for s in form.owned}
        for m in cand.members:
            sp = str(m.get("species") or "")
            fm = _form_of(m)
            if sp not in allowed_owned and fm not in allowed_owned and _species_key(sp) not in allowed_bases:
                errors.append(f"member outside owned pool: {sp}")
    posture = ctx.get("mega_posture") or "environment"
    if posture != "environment" and isinstance(sc.get("mega_plan"), dict):
        mc = int(sc["mega_plan"].get("registered_mega_count") or 0)
        ok = (posture == "none" and mc == 0) or (posture == "single" and mc == 1) or (posture == "multi" and mc >= 2)
        if not ok:
            errors.append(f"registered Mega count {mc} violates explicit mega_posture={posture!r}")
    return errors


_FIX_REPLACE = re.compile(r"^[^:]+:\s*(?:item|ability)\s+(.+?)\s+->\s+(.+?)(?:\s+\(|$)")


def _stale_fix_hits(cleaned: str, fixes: list[str]) -> list[str]:
    """Detect when pre-sanitize prose still cites a replaced item/ability without the final value."""
    hits: list[str] = []
    for fix in fixes:
        m = _FIX_REPLACE.match(str(fix or "").strip())
        if not m:
            continue
        old_val, new_val = m.group(1).strip(), m.group(2).strip()
        if not old_val or old_val == "None" or old_val == new_val:
            continue
        if re.search(rf"(?<![A-Za-z0-9]){re.escape(old_val)}(?![A-Za-z0-9])", cleaned) \
                and not re.search(rf"(?<![A-Za-z0-9]){re.escape(new_val)}(?![A-Za-z0-9])", cleaned):
            hits.append(f"rationale cites pre-fix value {old_val} replaced by {new_val}")
    return hits


def _rationale_authority(cand: _Candidate, sc: dict, assessment: dict,
                         goal_floors: list[dict]) -> str:
    """Serialize ONLY the final candidate team + same-run evaluated battery facts the rationale may cite.

    Raw free-text user goals are deliberately excluded so unmet soft wishes (e.g. an unbuilt
    'Build around Snorlax') never authorize the rationale to claim that species is on the team.
    """
    members_auth = [{
        "species": m.get("species"),
        "battle_form": _form_of(m),
        "item": m.get("item"),
        "ability": m.get("ability"),
        "nature": m.get("nature"),
        "moves": m.get("moves") or [],
        "spread": m.get("spread") or {},
    } for m in cand.members]
    mr = sc.get("matchup_risk") if isinstance(sc.get("matchup_risk"), dict) else {}
    cc = mr.get("check_coverage") if isinstance(mr.get("check_coverage"), dict) else {}
    return json.dumps({
        "team": members_auth,
        "mega_plan": sc.get("mega_plan"),
        "flags": sc.get("flags"),
        "threats": assessment,
        "holes": cc.get("holes") or [],
        "by_opponent": cc.get("by_opponent") or [],
        "contested": cc.get("contested") or [],
        "goal_floors": [g for g in goal_floors if g.get("inBattery")],
    }, ensure_ascii=False)


def _deterministic_rationale(cand: _Candidate, sc: dict, assessment: dict, lang: str) -> str:
    """Facts-only deterministic summary when model rationale is empty, ungrounded, or matchup was skipped."""
    forms = [_form_of(m) for m in cand.members if m.get("species")]
    names = ", ".join(forms)
    mega_count = int((sc.get("mega_plan") or {}).get("registered_mega_count") or 0)
    skipped = str(assessment.get("skipped") or "") if isinstance(assessment, dict) else ""
    holes = _holes(sc)
    worst = assessment.get("worst") if isinstance(assessment, dict) else None
    worst_opp = worst.get("opponent") if isinstance(worst, dict) else None
    if lang == "zh":
        parts = [f"终稿阵容由 {names} 组成（登记 Mega 槽位 {mega_count} 个，已通过确定性合法性与约束校验）。"]
        if skipped:
            parts.append("本次静态对位电池未完成计算，对位风险暂为未知。")
        elif holes:
            parts.append(f"静态 Top-{BUILDER_TOP_K} 对位中存在 {len(holes)} 个 C0/C1 缺口。")
        if worst_opp:
            parts.append(f"确定性确一暴露最广的对手为 {worst_opp}。")
        if cand.fixes:
            parts.append(f"构建期间已应用 {len(cand.fixes)} 项确定性合法性修正。")
        return "".join(parts)
    if lang == "ja":
        parts = [f"最終構築は {names} の6体で構成されています（登録メガ枠 {mega_count}、ルール・制約検証済み）。"]
        if skipped:
            parts.append("今回の静的対面チェックは未計算のため、対面リスクは不明です。")
        elif holes:
            parts.append(f"静的 Top-{BUILDER_TOP_K} 対面では C0/C1 の穴が {len(holes)} 件あります。")
        if worst_opp:
            parts.append(f"確定一発の露出が最も広い相手は {worst_opp} です。")
        if cand.fixes:
            parts.append(f"生成時に {len(cand.fixes)} 件の確定的修正を適用済みです。")
        return "".join(parts)
    parts = [f"Final validated roster: {names} ({mega_count} registered Mega slot(s))."]
    if skipped:
        parts.append("Static matchup battery was skipped; matchup risk is uncalculated.")
    elif holes:
        parts.append(f"Static Top-{BUILDER_TOP_K} checks show {len(holes)} C0/C1 hole(s).")
    if worst_opp:
        parts.append(f"Broadest guaranteed-OHKO exposure is against {worst_opp}.")
    if cand.fixes:
        parts.append(f"{len(cand.fixes)} deterministic legality fix(es) were applied.")
    return " ".join(parts)


def _audit_rationale(cand: _Candidate, sc: dict, assessment: dict, lang: str, known_ids: set,
                     goal_floors: list[dict]) -> dict[str, Any]:
    """Verify rationale strictly against final team + same-run battery; salvage or degrade."""
    from . import qa

    skipped = bool(isinstance(assessment, dict) and assessment.get("skipped"))
    raw = cand.rationale or ""
    if skipped:
        fallback = _deterministic_rationale(cand, sc, assessment, lang)
        return {"text": fallback, "passed": False, "degraded": True, "salvaged": False,
                "gateCodes": ["matchup_skipped"], "gateDetail": [str(assessment.get("skipped"))]}
    if not raw.strip():
        fallback = _deterministic_rationale(cand, sc, assessment, lang)
        return {"text": fallback, "passed": True, "degraded": False, "salvaged": False,
                "gateCodes": [], "gateDetail": []}
    cleaned = _clean_rationale(prose_gate.untranslate(raw), lang, known_ids)
    authority = _rationale_authority(cand, sc, assessment, goal_floors)
    found = prose_gate.problems(cleaned, lang, authority)
    if qa._TOOL_MARKUP.search(cleaned):
        found.append(("markup", "remove tool markup"))
    for stale_msg in _stale_fix_hits(cleaned, cand.fixes):
        found.append(("stale_fix", stale_msg))
    if not found:
        return {"text": cleaned, "passed": True, "degraded": False, "salvaged": False,
                "gateCodes": [], "gateDetail": []}
    codes = [c for c, _m in found]
    details = [m for _c, m in found]
    if set(codes) <= prose_gate.SALVAGEABLE:
        salvaged, kept = prose_gate.salvage(cleaned, authority)
        if kept > 0 and salvaged and not prose_gate.problems(salvaged, lang, authority) \
                and not qa._TOOL_MARKUP.search(salvaged):
            return {"text": salvaged, "passed": True, "degraded": False, "salvaged": True,
                    "gateCodes": codes, "gateDetail": details}
    fallback = _deterministic_rationale(cand, sc, assessment, lang)
    return {"text": fallback, "passed": False, "degraded": True, "salvaged": False,
            "gateCodes": codes, "gateDetail": details}


def _prepare(pool: Any, form: BuilderForm, progress: Callable[..., None], deadline: float,
             rng: random.Random | None = None, *, dedup_fetch: bool = False) -> tuple[dict, list[str], dict, list[dict], dict]:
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
    grounding = _ground(pool, form, skeletons, deadline, dedup_fetch=dedup_fetch)
    progress("ground", "done", {
        "detailSpecies": list(grounding["usage_details"].keys()),
        "megaOptions": [str(o.get("species")) for o in grounding["mega_options"]],
    }, strip_provenance({
        "usageDetails": grounding["usage_details"], "megaOptions": grounding["mega_options"],
        **({"anchorDexFacts": grounding["anchor_dex_facts"]} if grounding.get("anchor_dex_facts") else {}),
    }))
    return ctx, assumptions, frame_out, skeletons, grounding


def preview(pool: Any, form: BuilderForm, progress: Callable[..., None],
            *, pipeline: str | None = None, dedup_fetch: bool | None = None,
            snapshot_identity: dict[str, Any] | None = None) -> dict:
    deadline = time.monotonic() + BUILDER_DEADLINE_SECONDS
    pipeline_cfg = resolve_builder_pipeline(pipeline=pipeline, dedup_fetch=dedup_fetch)
    pinned_snapshot = dict(snapshot_identity) if isinstance(snapshot_identity, dict) else pinned_snapshot_identity()
    if not _snapshot_is_valid(pinned_snapshot):
        raise BuilderFailed("snapshot_unavailable")
    _ctx, _assumptions, _frame_out, skeletons, grounding = _prepare(
        pool, form, progress, deadline, dedup_fetch=pipeline_cfg["dedupFetch"],
    )
    _assert_snapshot_unchanged(pinned_snapshot)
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
          projection_dir: Path | None = None, explain_provider: LlmProvider | None = None,
          *, pipeline: str | None = None, dedup_fetch: bool | None = None,
          snapshot_identity: dict[str, Any] | None = None) -> dict:
    deadline = time.monotonic() + BUILDER_DEADLINE_SECONDS
    pipeline_cfg = resolve_builder_pipeline(pipeline=pipeline, dedup_fetch=dedup_fetch)
    pinned_snapshot = dict(snapshot_identity) if isinstance(snapshot_identity, dict) else pinned_snapshot_identity()
    if not _snapshot_is_valid(pinned_snapshot):
        raise BuilderFailed("snapshot_unavailable")
    seed = form.seed if form.seed is not None else secrets.randbits(32)
    ctx, assumptions, frame_out, skeletons, grounding = _prepare(
        pool, form, progress, deadline, random.Random(seed),
        dedup_fetch=pipeline_cfg["dedupFetch"],
    )
    _assert_snapshot_unchanged(pinned_snapshot)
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

    progress("generate", "running", None)
    assembler = _Assembler(explain_provider or provider, deadline, thinking=explain_provider is not None)
    try:
        return _build_with_assembler(
            pool, assembler, form, progress, deadline, seed, ctx, assumptions,
            frame_out, skeletons, grounding, goal_doc, mentions, offered, frame_for, seen, room,
            pipeline_cfg=pipeline_cfg, pinned_snapshot=pinned_snapshot,
        )
    except BuilderFailed as exc:
        if assembler.tokens and not exc.tokens:
            exc.tokens = assembler.tokens
        exc.usage_known = bool(assembler.metrics.get("usageKnown", True))
        raise
    except Exception as exc:
        if assembler.tokens and not getattr(exc, "tokens", 0):
            try:
                exc.tokens = assembler.tokens
            except Exception:
                pass
        try:
            exc.usage_known = bool(assembler.metrics.get("usageKnown", True))
        except Exception:
            pass
        raise


def _build_with_assembler(
    pool: Any, assembler: _Assembler, form: BuilderForm, progress: Callable[..., None],
    deadline: float, seed: int, ctx: dict, assumptions: list[str], frame_out: dict,
    skeletons: list[dict], grounding: dict, goal_doc: dict | None, mentions: list[dict],
    offered: list[dict], frame_for: dict[str, Any], seen: list[list[str]], room: bool,
    *, pipeline_cfg: dict[str, Any] | None = None, pinned_snapshot: dict[str, Any] | None = None,
) -> dict:
    active_pipeline = pipeline_cfg or {"mode": "legacy", "dedupFetch": False}
    dedup_meta_ranking_saved = False
    reasks = 0
    on_frame = lambda lbl: f" Build on frame_id {frame_for[lbl]} unless hard constraints rule it out." if lbl in frame_for else ""  # noqa: E731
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
    requested_candidates = max(1, min(form.candidates, len(CANDIDATE_LABELS)))
    dropped_reasons: list[dict[str, Any]] = []

    def settle(c: _Candidate) -> None:
        canonicalize_members(pool, c.members, deadline)
        c.original_members = json.loads(json.dumps(c.members, ensure_ascii=False))
        try:
            san_fixes = sanitize_members(pool, c.members, deadline, ctx=ctx)
        except TypeError:
            san_fixes = sanitize_members(pool, c.members, deadline)
        c.fixes = san_fixes + _meet_mega_posture(c.members, ctx, grounding["mega_options"])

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
    for lbl in CANDIDATE_LABELS[1:requested_candidates]:
        try:
            members, fid, rat = assembler.ask({"instruction": (
                f"Assemble candidate {lbl}: a DIFFERENT team with at least two members differing from earlier candidates."
                + on_frame(lbl) + " Same strict JSON shape.")})
        except BuilderFailed:
            dropped_reasons.append({"label": lbl, "stage": "generate", "reason": "generation_failed"})
            break
        cand = _Candidate(lbl, members, fid, rat, [])
        settle(cand)
        cand = vary(cand)
        dup = next((o.label for o in cands if cand.content() == o.content()), None)
        if dup is None:
            cands.append(cand)
        else:
            dropped_reasons.append({"label": lbl, "stage": "generate", "reason": f"duplicate_of:{dup}"})

    def report_generate() -> None:
        fixes = [f"{c.label}: {f}" for c in cands for f in c.fixes]
        progress("generate", "done", {"team": [m["species"] for m in cands[0].members], "candidates": len(cands),
                                      **({"fixes": fixes} if fixes else {})},
                 {"candidates": [{"label": c.label, "team": c.members} for c in cands], **({"fixes": fixes} if fixes else {})})

    report_generate()
    battery: set[str] = set()
    if mentions:
        cached_rows = grounding.get("_ranking_rows") if active_pipeline.get("dedupFetch") else None
        if isinstance(cached_rows, list):
            dedup_meta_ranking_saved = True
            battery = {
                str(r.get("pokemon_en") or r.get("name"))
                for r in cached_rows[:BUILDER_TOP_K]
                if isinstance(r, dict) and (r.get("pokemon_en") or r.get("name"))
            }
        else:
            try:
                rk = pool.request_json("meta", ["ranking", "--format", form.format, "--limit", str(BUILDER_TOP_K), "--output", "json"],
                                       timeout=min(30.0, max(1.0, deadline - time.monotonic())))
                battery = {str(r.get("pokemon_en") or r.get("name")) for r in (rk or {}).get("rows") or []
                           if isinstance(r, dict) and (r.get("pokemon_en") or r.get("name"))}
            except Exception:
                battery = set()

    enforce_no_verbatim = not form.owned or len(form.owned) > 6
    while True:
        _assert_snapshot_unchanged(pinned_snapshot)
        bindings = []
        for c in cands:
            core_sp = ({cc.get("species") for s in skeletons if s.get("frame_id") == c.frame_id
                        for cc in (s.get("core_candidates") or [])}
                       if c.frame_id in known_ids else set())
            bindings.append({"frame_id": c.frame_id, "off_meta": [], "off_meta_build": False,
                             "deviations": [{"species": m["species"], "reason": "usage fill"} for m in c.members if m["species"] not in core_sp]})
        slate_doc = {"context": ctx, "teams": [c.team_json(form.format) for c in cands], "frame_bindings": bindings}
        progress("evaluate", "running", None)
        slate_out = _op_result(_team_session(pool, [{"op": "slate-evaluate", "file": slate_doc, "top_k": BUILDER_TOP_K, "frame_output": frame_out}], deadline)[0])
        _assert_snapshot_unchanged(pinned_snapshot)
        slated_list = slate_out.get("candidates") or []
        survivors_set = set(slate_out.get("survivors") or [])
        failing: dict[int, dict] = {}
        for i, c in enumerate(cands):
            sc = slated_list[i] if i < len(slated_list) and isinstance(slated_list[i], dict) else {}
            leg = sc.get("legality") or {}
            hard_errors = _verify_candidate_constraints(c, sc, ctx, form)
            overlap = sc.get("library_overlap") if isinstance(sc.get("library_overlap"), dict) else None
            verbatim_ids = list((overlap or {}).get("verbatim_ids") or [])
            verbatim_fail = bool(enforce_no_verbatim and verbatim_ids)
            if i not in survivors_set or leg.get("status") != "valid" or hard_errors or verbatim_fail:
                elim = sc.get("eliminated") if isinstance(sc.get("eliminated"), dict) else {}
                funnel_reasons = [str(r) for r in (elim.get("reasons") or []) if r]
                funnel_reasons.extend(hard_errors)
                if verbatim_fail:
                    funnel_reasons.append(f"verbatim library copy ({', '.join(str(v) for v in verbatim_ids[:3])}) — vary the sets or members")
                failing[i] = {"legality_errors": leg.get("errors") or [], "legality_status": leg.get("status"),
                              "funnel_reasons": funnel_reasons,
                              "constraint_satisfaction": sc.get("constraint_satisfaction"),
                              "mega_registration": sc.get("mega_registration_assessment"),
                              **({"library_overlap": overlap} if verbatim_fail else {})}
        repairable = [i for i in failing if cands[i].repairs == 0]
        if repairable:
            repaired_any = False
            for i in repairable:
                c = cands[i]
                c.repairs += 1
                try:
                    c.members, c.frame_id, c.rationale = assembler.ask({
                        "candidate": c.label, "problems": prune(failing[i], **PRUNE_PROBLEMS),
                        "instruction": f"Candidate {c.label} FAILED deterministic validation. Fix every listed problem and return candidate {c.label} in strict JSON."})
                except BuilderFailed as exc:
                    failing[i].setdefault("funnel_reasons", []).append(f"repair_failed:{exc.code}")
                    if exc.code == "deadline":
                        break
                    continue
                settle(c)
                repaired_any = True
            if repaired_any:
                report_generate()
                continue
        raw_survivors = [i for i in range(len(cands)) if i not in failing]
        for i in range(len(cands)):
            if i in failing:
                dropped_reasons.append({
                    "label": cands[i].label, "stage": "evaluate",
                    "reasons": failing[i].get("funnel_reasons") or [str(failing[i].get("legality_status") or "invalid")],
                })
        # Post-repair deduplication: a repaired candidate that collapsed onto an earlier survivor is dropped.
        survivors: list[int] = []
        seen_contents: dict[str, str] = {}
        for i in raw_survivors:
            fp = cands[i].content()
            if fp in seen_contents:
                dropped_reasons.append({
                    "label": cands[i].label, "stage": "dedup",
                    "reason": f"duplicate_of:{seen_contents[fp]}",
                })
                continue
            seen_contents[fp] = cands[i].label
            survivors.append(i)
        if not survivors:
            raise BuilderFailed("generation_failed", assembler.tokens)
        break

    progress("evaluate", "done", {
        "legality": "valid", "candidates": len(survivors),
        "megaCount": int(((slated_list[survivors[0]] if survivors[0] < len(slated_list) else {}).get("mega_plan") or {}).get("registered_mega_count") or 0),
    })
    progress("audit", "running", None)

    delivered = [(i, cands[i]) for i in survivors]
    candidate_assumptions = assumptions + ["compared_candidates" if len(delivered) > 1 else "single_candidate"]
    goal_floors = _goal_floors(mentions, slate_out, delivered, battery) if mentions else []
    comparison = _comparison(slate_out, delivered) if len(delivered) > 1 else None
    results = []
    rationale_gates: list[list[str]] = []
    rationale_gate_details: list[list[str]] = []
    rationale_salvaged: list[str] = []
    audit_violations: list[str] = []
    any_rationale_degraded = False
    for idx, cand in delivered:
        sc = slated_list[idx] if idx < len(slated_list) and isinstance(slated_list[idx], dict) else {}
        leg = sc.get("legality") or {}
        mr = sc.get("matchup_risk") if isinstance(sc.get("matchup_risk"), dict) else {}
        assessment = grade_matchup_threats(mr, team_size=len([m for m in cand.members if m.get("species")]))
        matchup_skipped = str(assessment.get("skipped") or "")
        threat_rows = [{"opponent": row["opponent"], "member": r["member"], "move": r["move"]}
                       for row in assessment["opponents"] for r in row["routes"]]
        worst = ({"opponent": assessment["opponents"][0]["opponent"],
                  "member": assessment["opponents"][0]["routes"][0]["member"],
                  "move": assessment["opponents"][0]["routes"][0]["move"]} if assessment["worst"] else None)
        rat_audit = _audit_rationale(cand, sc, assessment, form.lang, known_ids, goal_floors)
        if rat_audit["gateCodes"]:
            rationale_gates.append(rat_audit["gateCodes"])
            rationale_gate_details.append(rat_audit["gateDetail"])
        if rat_audit["salvaged"]:
            rationale_salvaged.append(cand.label)
        if matchup_skipped:
            audit_violations.append(f"{cand.label}:matchup_skipped")
        if rat_audit["degraded"]:
            any_rationale_degraded = True
            non_skip_codes = [code for code in rat_audit["gateCodes"] if code != "matchup_skipped"]
            if non_skip_codes:
                audit_violations.append(f"{cand.label}:rationale_degraded:{','.join(non_skip_codes)}")
        overlap = sc.get("library_overlap") if isinstance(sc.get("library_overlap"), dict) else None
        from .. import mappers as _mappers
        cand_slot_duty = _mappers.map_slot_duty((sc.get("selection") or {}).get("slot_duty"))
        results.append({
            "label": cand.label, "team": cand.team_json(form.format),
            "legality": {"status": str(leg.get("status") or "valid"), "confidence": leg.get("confidence")},
            "worstMatchup": worst, "threats": threat_rows[:5], "matchupThreats": assessment,
            **({"matchupSkipped": matchup_skipped} if matchup_skipped else {}),
            "megaCount": int((sc.get("mega_plan") or {}).get("registered_mega_count") or 0),
            **({"slotDuty": cand_slot_duty} if cand_slot_duty else {}),
            "repaired": cand.repairs > 0,
            **({"rationale": rat_audit["text"]} if rat_audit["text"] else {}),
            **({"rationaleDegraded": True} if rat_audit["degraded"] else {}),
            **({"fixes": list(cand.fixes)} if cand.fixes else {}),
            **({"libraryOverlap": overlap} if overlap else {}),
            **({"goalFor": cand.goal_for} if cand.goal_for else {}),
        })

    checked_counts = {
        "candidates": len(results),
        "constraintsVerified": len(results),
        "matchupEvaluated": sum(1 for r in results if not r.get("matchupSkipped")),
        "rationaleChecked": sum(1 for _i, c in delivered if (c.rationale or "").strip()),
        "rationaleDegraded": sum(1 for r in results if r.get("rationaleDegraded")),
    }
    audit_pass = len(audit_violations) == 0
    progress("audit", "done", {"violations": len(audit_violations)},
             {"checked": checked_counts, "violations": audit_violations})

    first = results[0]
    goal_out = {"text": goal_doc["text"], "floors": goal_floors} if goal_doc else None
    return {
        **{k: first[k] for k in ("team", "legality", "worstMatchup", "threats", "matchupThreats", "megaCount")},
        **({"slotDuty": first["slotDuty"]} if first.get("slotDuty") else {}),
        **({"matchupSkipped": first["matchupSkipped"]} if first.get("matchupSkipped") else {}),
        **({"rationale": first["rationale"]} if first.get("rationale") else {}),
        **({"rationaleDegraded": True} if any_rationale_degraded else {}),
        **({"fixes": first["fixes"]} if first.get("fixes") else {}),
        **({"libraryOverlap": first["libraryOverlap"]} if first.get("libraryOverlap") else {}),
        **({"candidates": results} if len(results) > 1 else {}),
        **({"comparison": comparison} if comparison else {}),
        **({"goal": goal_out} if goal_out else {}),
        "droppedCandidates": max(0, requested_candidates - len(results)),
        **({"droppedReasons": dropped_reasons} if dropped_reasons else {}),
        "audit": {"pass": audit_pass, "checked": checked_counts,
                  **({"violations": audit_violations} if audit_violations else {})},
        "checkpointDecisions": 0,
        "assumptions": candidate_assumptions,
        "slateTopK": BUILDER_TOP_K,
        "repaired": any(c.repairs for _i, c in delivered),
        "tokens": assembler.tokens,
        "requestedCandidates": requested_candidates,
        "deliveredCandidates": len(results),
        **({"rationaleGate": rationale_gates} if rationale_gates else {}),
        **({"rationaleGateDetail": rationale_gate_details} if rationale_gate_details else {}),
        **({"rationaleSalvaged": rationale_salvaged} if rationale_salvaged else {}),
        **assembler.metrics,
        "variation": {"seed": seed, "frames": {c.label: c.frame_id for _i, c in delivered},
                      "drawn": [s.get("frame_id") for s in offered], "reasks": reasks},
        "pipeline": {
            "mode": active_pipeline["mode"],
            "dedupFetch": bool(active_pipeline.get("dedupFetch")),
            "dedupMetaRankingSaved": dedup_meta_ranking_saved,
            "snapshot": pinned_snapshot or {"season": None, "rule": None},
        },
    }
