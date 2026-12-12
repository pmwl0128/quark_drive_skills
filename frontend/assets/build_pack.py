#!/usr/bin/env python
"""Build the Pokemon Champions web image asset pack (frontend/design.md §12 图片资产).

Reconciles the dex's exact forms + items (the canonical roster — the ONLY authority) against the
licensed sprite sources, then emits the content-addressed pack + manifest that
`asset-manifest.schema.json` governs:

    python frontend/assets/build_pack.py report   # coverage reconciliation only (no files written)
    python frontend/assets/build_pack.py build    # write pack/ (files + manifest.json) and validate
    python frontend/assets/build_pack.py add-missing # incrementally add new dex entries to pack/
    python frontend/assets/build_pack.py repack   # re-encode the committed pack; needs no upstream sources
    python frontend/assets/build_pack.py validate # exact committed dex coverage; needs no research cache

Files are lossless WebP (see ENCODING). `repack` exists because the pack is committed while the
sprite sources are research caches: it re-derives every file through the same encoder `build` uses,
so an encoding change never requires the upstream trees.

Sources (usage confirmed 2026-07-13 — recorded per-asset in `provenance.rights_note`):
  - darkstormgames/champions-calc  `public/sprites/formes` + `items` (research cache; main source)
  - SebNotFound/champions-calc     `public/sprites/champions` (Champions original Megas)
  - rh-hideout/pokeemerald-expansion `graphics/items/icons` (new Champions Mega stones)
  - frontend/assets/curated/items/     maintainer-supplied item art (slug named, committed)
  - PokeAPI/sprites via jsDelivr   forms/items the Champions repos lack (mirrored into .cache)

Matching is EXPLICIT: dex canonical -> source filename via rules + a reviewed override table.
No runtime fuzzy matching; anything unmatched is reported, never guessed.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Callable

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parents[1]
DEX_DB = PROJECT_ROOT / ".agents/skills/pokemon-champions-dex/data/champions_dex.sqlite"
CACHE = PROJECT_ROOT / ".cache/foundation-tests/independent-calcs"
FORMES = CACHE / "darkstorm/public/sprites/formes"
ITEMS = CACHE / "darkstorm/public/sprites/items"
EXO = CACHE / "exo/public/sprites/champions"
PACK = HERE / "pack"
SCHEMA = HERE / "asset-manifest.schema.json"

POKEAPI_MIRROR = PROJECT_ROOT / ".cache/web-assets/pokeapi"
EXO_MIRROR = PROJECT_ROOT / ".cache/web-assets/exo"
POKEEMERALD = PROJECT_ROOT / ".cache/web-assets/pokeemerald-expansion"
BULBAGARDEN_CACHE = PROJECT_ROOT / ".cache/web-assets/bulbagarden-champions"
BULBAGARDEN_BAG_DIR = BULBAGARDEN_CACHE / "bag_sprites"
BULBAGARDEN_BAG_META = BULBAGARDEN_CACHE / "bag_imageinfo.json"
JSDELIVR = "https://cdn.jsdelivr.net/gh/PokeAPI/sprites@master/sprites"
EXO_REMOTE_REVISION = "c900836"
EXO_REMOTE_RETRIEVED_AT = "2026-10-11T10:07:50+00:00"
EXO_RAW_BASE = f"https://raw.githubusercontent.com/SebNotFound/champions-calc/{EXO_REMOTE_REVISION}/public/sprites/champions"

PROVIDERS = {
    "darkstorm": {
        "provider": "darkstormgames/champions-calc",
        "source_url": "https://github.com/darkstormgames/champions-calc",
        "dir": CACHE / "darkstorm",
    },
    "exo": {
        "provider": "SebNotFound/champions-calc",
        "source_url": "https://github.com/SebNotFound/champions-calc",
        "dir": CACHE / "exo",
    },
    "bulbagarden_bag": {
        "provider": "Bulbagarden Archives (Champions Bag sprites)",
        "source_url": "https://archives.bulbagarden.net/wiki/Category:Champions_Bag_sprites",
        "dir": None,
        "license": "Pokemon artwork rights remain with The Pokemon Company and original owners.",
        "rights_note": ("Official Pokemon Champions Bag sprites mirrored via Bulbagarden Archives "
                        "MediaWiki API; non-commercial fan use."),
    },
    "pokeemerald": {
        "provider": "rh-hideout/pokeemerald-expansion",
        "source_url": "https://github.com/rh-hideout/pokeemerald-expansion",
        "dir": POKEEMERALD,
        "license": ("No repository-wide asset license declared; Pokemon artwork rights remain "
                    "with the original owners."),
        "rights_note": "Attributed community sprite source; non-commercial fan use.",
    },
    "pokeapi": {
        "provider": "PokeAPI/sprites (GitHub, via jsDelivr)",
        "source_url": "https://github.com/PokeAPI/sprites",
        "dir": None,
    },
    "curated": {
        "provider": "project-curated (maintainer-supplied)",
        "source_url": "https://github.com/pokemon-champion/pokemon_champion_agent_dev",
        "dir": None,
    },
}

# PokeAPI covers what neither Champions repo carries. Base forms use the national dex number as
# the sprite id; VARIANT ids were resolved once against the live PokeAPI (2026-07-13) and pinned
# here explicitly — never guessed at build time.
POKEAPI_POKEMON_IDS: dict[str, int] = {
    "Raichu-Alola": 10100,
    "Persian-Alola": 10108,
    "Mega Sceptile": 10065,
    "Mega Blaziken": 10050,
    "Mega Swampert": 10064,
    "Mega Mawile": 10052,
    "Mega Latias": 10062,
    "Mega Latios": 10063,
    "Mega Salamence": 10089,
    "Mega Metagross": 10076,
    "Greninja-Bond": 658,
    "Toxtricity-Low Key": 10184,
    "Indeedee-F": 10186,
    "Squawkabilly-Yellow": 10261,
    "Tatsugiri-Curly": 978,
    "Tatsugiri-Droopy": 10258,
    "Tatsugiri-Stretchy": 10259,
}
EXO_OVERRIDES: dict[str, str] = {
    "Mega Tatsugiri": "tatsugiri-curly-mega.png",
}
# Prefer the reviewed crescent-wing official pose even if a calculator later adds a tiny sprite.
POKEAPI_ARTWORK_PREFERRED = {"Salamence": 373, "Mega Salamence": 10089}
POKEAPI_ARTWORK_REVISION = "2ecb4eeacd5a1718621fc30f12772e3f60d830b9"
POKEAPI_RIGHTS_NOTE = ("Official Pokemon artwork mirrored by PokeAPI; artwork rights remain with "
                      "The Pokemon Company and original owners; non-commercial fan use.")
# Maintainer-curated originals (slug-named, committed): the item long tail darkstorm lacks. M-C adds
# several standard items whose exact PokeAPI slugs are pinned here, plus five new Mega stones for
# which PokeAPI publishes item records but no sprites; those come from one revision-stamped community
# source instead of being fabricated from Pokemon art.
CURATED_ITEMS = HERE / "curated/items"
POKEAPI_ITEMS = {
    "Air Balloon": "air-balloon",
    "Binding Band": "binding-band",
    "Eject Button": "eject-button",
    "Electric Seed": "electric-seed",
    "Grassy Seed": "grassy-seed",
    "Leek": "stick",  # PokeAPI retains the pre-Gen-8 English asset slug.
    "Misty Seed": "misty-seed",
    "Normal Gem": "normal-gem",
    "Psychic Seed": "psychic-seed",
    "Red Card": "red-card",
    "Rocky Helmet": "rocky-helmet",
    "Salamencite": "salamencite",
    "Terrain Extender": "terrain-extender",
}
POKEEMERALD_ITEM_FILES = {
    "Absolite Z": "absolite_z.png",
    "Baxcalibrite": "baxcalibrite.png",
    "Garchompite Z": "garchompite_z.png",
    "Golisopite": "golisopite.png",
    "Lucarionite Z": "lucarionite_z.png",
}
RIGHTS_NOTE = ("Redistribution for this fan project confirmed with the upstream maintainer "
               "(recorded 2026-07-13). Pokemon artwork rights remain with The Pokemon Company; "
               "non-commercial fan use.")

# --- explicit overrides (dex canonical -> source filename), reviewed by hand -----------------
# Default-form naming drift: the dex's bare canonical IS a specific form upstream names explicitly.
POKEMON_OVERRIDES: dict[str, str] = {
    "Basculegion": "0902_M.png",         # no bare 0902.png, only _M/_F
    "Mimikyu": "0778_Disguised.png",
    "Aegislash": "0681_Shield.png",
    "Meowstic": "0678_M.png",
    "Morpeko": "0877_Full-Belly.png",
    "Palafin": "0964_Zero.png",
    "Maushold": "0925_Four.png",         # default = Family of Four
    "Alcremie": "0869_Form_AA.png",
    "Furfrou": "0676_Natural.png",
    "Vivillon": "0666_Fancy.png",        # the only Vivillon pattern upstream ships
    "Florges": "0671_Red.png",           # default = Red Flower
    "Gourgeist-Average": "0711_Medium.png",
    "Gourgeist-Super": "0711_Jumbo.png",
}
ITEM_OVERRIDES: dict[str, str] = {}


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower().replace("'", ""))
    return s.strip("-")


POKEEMERALD_COLOR_KEY = (255, 0, 128)
POKEEMERALD_COLOR_KEY_ASSETS = frozenset(
    f"item:{slugify(name)}" for name in POKEEMERALD_ITEM_FILES
)


def dex_rows() -> list[sqlite3.Row]:
    con = sqlite3.connect(DEX_DB)
    try:
        con.row_factory = sqlite3.Row
        return con.execute(
            "select canonical, national_dex_no, is_mega, base_species from pokemon "
            "order by national_dex_no, canonical"
        ).fetchall()
    finally:
        con.close()


def dex_items() -> list[str]:
    con = sqlite3.connect(DEX_DB)
    try:
        return [r[0] for r in con.execute("select canonical from items order by canonical")]
    finally:
        con.close()


def darkstorm_candidate(row: sqlite3.Row) -> str:
    """Rule-based darkstorm formes filename for a dex row (override table wins).

    Form detection uses the dex's base_species, NOT a '-' split: hyphenated species names
    (Kommo-o) have base_species == canonical and must resolve to the bare number."""
    c: str = row["canonical"]
    if c in POKEMON_OVERRIDES:
        return POKEMON_OVERRIDES[c]
    no = f"{row['national_dex_no']:04d}"
    if c.startswith("Mega "):
        rest = c[5:]
        parts = rest.rsplit(" ", 1)
        variant = parts[1] if len(parts) == 2 and len(parts[1]) == 1 else ""
        return f"{no}_Mega{'-' + variant if variant else ''}.png"
    base = row["base_species"] or c
    if c != base and c.startswith(base + "-"):
        return f"{no}_{c[len(base) + 1:]}.png"      # Alola / Hisui / Wash / Paldea-Aqua / F ...
    return f"{no}.png"


def exo_candidate(canonical: str) -> str:
    """Champions original Megas in the EXO tree: 'Mega <Base> [X|Y|Z]' -> '<base>-mega[-x]'."""
    if canonical in EXO_OVERRIDES:
        return EXO_OVERRIDES[canonical]
    rest = canonical[5:]
    parts = rest.rsplit(" ", 1)
    if len(parts) == 2 and len(parts[1]) == 1:
        return f"{slugify(parts[0])}-mega-{parts[1].lower()}.png"
    return f"{slugify(rest)}-mega.png"


def _pokeapi_ref(kind: str, ident: str, *, revision: str | None = None) -> dict:
    """Mirror-file + upstream-URL pair for a PokeAPI sprite (downloaded on build, cached)."""
    rel = f"{kind}/{ident}.png"
    base = f"https://cdn.jsdelivr.net/gh/PokeAPI/sprites@{revision}/sprites" if revision else JSDELIVR
    mirror = POKEAPI_MIRROR / revision if revision else POKEAPI_MIRROR
    return {"source": "pokeapi", "path": mirror / rel, "url": f"{base}/{rel}",
            "revision": revision or "master"}


def _pokeapi_artwork_ref(ident: int) -> dict:
    return _pokeapi_ref("pokemon/other/official-artwork", str(ident),
                        revision=POKEAPI_ARTWORK_REVISION)


def _bulbagarden_bag_index() -> dict[str, dict]:
    """Map normalized canonical item key -> {path, title, url, sha1, timestamp} from cache."""
    if not BULBAGARDEN_BAG_META.is_file() or not BULBAGARDEN_BAG_DIR.is_dir():
        return {}
    meta = json.loads(BULBAGARDEN_BAG_META.read_text(encoding="utf-8"))
    out: dict[str, dict] = {}
    for title, info in meta.items():
        fname = title.replace("File:", "").replace(" ", "_")
        p = BULBAGARDEN_BAG_DIR / fname
        if not p.is_file():
            continue
        k = (title.lower().replace("file:", "").replace("bag ", "")
             .replace(" champs sprite.png", "").replace(" sprite.png", "")
             .replace(".png", "").strip())
        norm = k.replace("'", "").replace("-", " ")
        out[norm] = {
            "source": "bulbagarden_bag",
            "path": p,
            "title": title,
            "url": info.get("url") or PROVIDERS["bulbagarden_bag"]["source_url"],
            "revision": info.get("sha1") or "unknown",
            "retrieved_at": info.get("timestamp") or datetime.fromtimestamp(
                p.stat().st_mtime, tz=timezone.utc
            ).isoformat(timespec="seconds"),
        }
    return out


def reconcile() -> dict:
    """dex canonical -> {source, path[, url]} for every pokemon + item; plus unmatched lists."""
    pokemon: dict[str, dict] = {}
    missing_pokemon: list[str] = []
    for row in dex_rows():
        c = row["canonical"]
        if c in POKEAPI_ARTWORK_PREFERRED:
            pokemon[c] = {**_pokeapi_artwork_ref(POKEAPI_ARTWORK_PREFERRED[c]), "row": row}
            continue
        ds = FORMES / darkstorm_candidate(row)
        if ds.exists():
            pokemon[c] = {"source": "darkstorm", "path": ds, "row": row}
            continue
        if c.startswith("Mega "):
            ex = EXO / exo_candidate(c)
            if ex.exists():
                pokemon[c] = {"source": "exo", "path": ex, "row": row}
                continue
        # last resort: PokeAPI (base form = national number; variants pinned explicitly)
        if c in POKEAPI_POKEMON_IDS or c == (row["base_species"] or c):
            ident = POKEAPI_POKEMON_IDS.get(c, row["national_dex_no"])
            pokemon[c] = {**_pokeapi_artwork_ref(ident), "row": row}
            continue
        missing_pokemon.append(c)

    items: dict[str, dict] = {}
    missing_items: list[str] = []
    bulba_bag = _bulbagarden_bag_index()
    for name in dex_items():
        fname = ITEM_OVERRIDES.get(name, f"{slugify(name)}.png")
        # darkstorm first (top level, then its two subfolders), then curated originals,
        # then official Champions Bag sprites from Bulbagarden Archives before legacy fallbacks.
        for src, d in (("darkstorm", ITEMS), ("darkstorm", ITEMS / "mega-stones"),
                       ("darkstorm", ITEMS / "misc"), ("curated", CURATED_ITEMS)):
            if (d / fname).exists():
                items[name] = {"source": src, "path": d / fname}
                break
        else:
            bnorm = name.lower().replace("'", "").replace("-", " ")
            if bnorm in bulba_bag:
                items[name] = bulba_bag[bnorm]
                continue
            if name in POKEAPI_ITEMS:
                items[name] = _pokeapi_ref("items", POKEAPI_ITEMS[name])
                continue
            community = POKEEMERALD_ITEM_FILES.get(name)
            community_path = POKEEMERALD / "graphics/items/icons" / str(community)
            if community and community_path.exists():
                items[name] = {"source": "pokeemerald", "path": community_path}
                continue
            missing_items.append(name)
    return {"pokemon": pokemon, "missing_pokemon": missing_pokemon,
            "items": items, "missing_items": missing_items}


def fetch_pokeapi(rec: dict) -> None:
    """Download any missing PokeAPI mirror files (one-off; the mirror is a permanent cache)."""
    import urllib.request
    wanted = [v for v in [*rec["pokemon"].values(), *rec["items"].values()]
              if v.get("source") == "pokeapi" and not v["path"].exists()]
    for v in wanted:
        v["path"].parent.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(v["url"], headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            v["path"].write_bytes(resp.read())
        print(f"  fetched {v['url']}")


def report(rec: dict) -> None:
    def summarize(label: str, hits: dict, missing: list[str]) -> None:
        by_src: dict[str, int] = {}
        pending = 0
        for v in hits.values():
            by_src[v["source"]] = by_src.get(v["source"], 0) + 1
            if v["source"] == "pokeapi" and not v["path"].exists():
                pending += 1
        note = f", {pending} pokeapi download pending" if pending else ""
        print(f"{label}: {len(hits)}/{len(hits) + len(missing)} matched "
              f"({', '.join(f'{k} {n}' for k, n in sorted(by_src.items()))}{note})")
        for c in missing:
            print(f"  MISSING {label}: {c}")
    summarize("pokemon", rec["pokemon"], rec["missing_pokemon"])
    summarize("item", rec["items"], rec["missing_items"])


# --- pack build -------------------------------------------------------------------------------

def _git_stamp(repo: Path) -> tuple[str, str]:
    def g(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()
    return g("rev-parse", "--short", "HEAD"), g("log", "-1", "--format=%cI")


# Pack encoding. Lossless WebP is ~31% smaller than optimized PNG on this roster (measured over
# all 779 files) at identical pixels — these are 64-192px sprites with alpha, where lossy WebP's
# ringing on sharp edges is plainly visible, so the lossy mode is deliberately not offered.
ENCODING = {"format": "WEBP", "suffix": "webp", "media_type": "image/webp",
            "options": {"lossless": True, "quality": 100, "method": 6}}


def _encode_bytes(img) -> bytes:
    """The single encoder both `build` (from upstream sources) and `repack` go through."""
    buf = io.BytesIO()
    img.save(buf, format=ENCODING["format"], **ENCODING["options"])
    return buf.getvalue()


def _encode_pokemon_images(img) -> dict[str, bytes]:
    """Keep a native-resolution card and a compact 64px list image, never upscale originals."""
    from PIL import Image
    rgba = img.convert("RGBA")
    card = _encode_bytes(rgba)
    dense = rgba.copy()
    dense.thumbnail((64, 64), Image.LANCZOS)
    return {"card": card, "dense": _encode_bytes(dense) if rgba.size != dense.size else card}


def _normalize_item_image(img, *, apply_pokeemerald_color_key: bool):
    """Restore alpha for GBA item art whose palette index 0 is exported as opaque magenta."""
    rgba = img.convert("RGBA")
    if not apply_pokeemerald_color_key:
        return rgba
    rgba.putdata([
        (*pixel[:3], 0) if pixel[:3] == POKEEMERALD_COLOR_KEY else pixel
        for pixel in rgba.getdata()
    ])
    return rgba


def _emit(payload: bytes, rel_dir: str, stem: str, files_dir: Path) -> tuple[str, dict]:
    from PIL import Image
    sha = hashlib.sha256(payload).hexdigest()
    name = f"{stem}.{sha[:8]}.{ENCODING['suffix']}"
    out = files_dir / rel_dir / name
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(payload)
    with Image.open(io.BytesIO(payload)) as im:
        w, h = im.size
    return f"files/{rel_dir}/{name}", {"sha256": sha, "media_type": ENCODING["media_type"],
                                       "width": w, "height": h, "bytes": len(payload)}


def build(rec: dict) -> None:
    from PIL import Image
    if rec["missing_pokemon"] or rec["missing_items"]:
        raise RuntimeError(
            f"asset inputs do not cover the dex: {len(rec['missing_pokemon'])} pokemon / "
            f"{len(rec['missing_items'])} items unmatched")
    PACK.mkdir(exist_ok=True)
    files_dir = PACK / "files"
    if files_dir.exists():
        shutil.rmtree(files_dir)      # full rebuild — stale content-hashed files must not linger
    stamps = {k: _git_stamp(v["dir"]) for k, v in PROVIDERS.items() if v["dir"]}
    assets: list[dict] = []

    def provenance(hit: dict) -> dict:
        src = hit["source"]
        base = {k: PROVIDERS[src][k] for k in ("provider", "source_url")}
        if src == "bulbagarden_bag":
            return {
                "provider": PROVIDERS[src]["provider"],
                "source_url": hit["url"],
                "revision": hit["revision"],
                "retrieved_at": hit["retrieved_at"],
                "license": PROVIDERS[src]["license"],
                "rights_note": PROVIDERS[src]["rights_note"],
            }
        if src in ("pokeapi", "curated"):
            mtime = datetime.fromtimestamp(hit["path"].stat().st_mtime, tz=timezone.utc)
            extra = {"source_url": hit["url"], "revision": hit["revision"]} if src == "pokeapi" else {}
            return {**base, **extra, "retrieved_at": mtime.isoformat(timespec="seconds"),
                    "license": "Artwork rights with original owners.",
                    "rights_note": POKEAPI_RIGHTS_NOTE if src == "pokeapi" else RIGHTS_NOTE}
        rev, retrieved = stamps[src]
        return {**base, "revision": rev, "retrieved_at": retrieved,
                "license": PROVIDERS[src].get(
                    "license", "Repository GPL-3.0; artwork rights with original owners."),
                "rights_note": PROVIDERS[src].get("rights_note", RIGHTS_NOTE)}

    for canonical, hit in sorted(rec["pokemon"].items(), key=lambda kv: kv[0]):
        row = hit["row"]
        key = slugify(canonical)
        with Image.open(hit["path"]) as im:
            images = _encode_pokemon_images(im)
            card, dense = images["card"], images["dense"]
        card_path, card_meta = _emit(card, "pokemon", f"{key}.card", files_dir)
        dense_path, dense_meta = _emit(dense, "pokemon", f"{key}.dense", files_dir)
        assets.append({
            "key": f"pokemon:{key}", "kind": "pokemon",
            "national_dex": row["national_dex_no"], "form_key": key, "match": "exact",
            "files": {"card": {"path": card_path, **card_meta},
                      "dense": {"path": dense_path, **dense_meta}},
            "provenance": provenance(hit),
        })

    for name, hit in sorted(rec["items"].items()):
        key = slugify(name)
        with Image.open(hit["path"]) as im:
            im = _normalize_item_image(
                im, apply_pokeemerald_color_key=hit["source"] == "pokeemerald"
            )
            if max(im.size) > 64:            # curated originals arrive at 120-256px
                im = im.resize((64, 64), Image.LANCZOS)
            payload = _encode_bytes(im)
        rel, meta = _emit(payload, "items", f"{key}.dense", files_dir)
        assets.append({
            "key": f"item:{key}", "kind": "item", "match": "exact",
            "files": {"dense": {"path": rel, **meta}},
            "provenance": provenance(hit),
        })

    manifest = {
        "schema_version": "1",
        "asset_pack_version": "0.1.0",
        # Standalone pack id; the web release pipeline stamps its own deployment_id when it
        # bundles this pack with a deployment (design.md §7.1 atomic binding).
        "deployment_id": "pack-0.1.0",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "assets": assets,
    }
    _write_manifest(manifest, files_dir)


def _write_manifest(manifest: dict, files_dir: Path) -> None:
    import jsonschema
    jsonschema.validate(manifest, json.loads(SCHEMA.read_text(encoding="utf-8")))
    (PACK / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                        encoding="utf-8")
    total_bytes = sum(f.stat().st_size for f in files_dir.rglob("*") if f.is_file())
    print(f"pack: {len(manifest['assets'])} assets, "
          f"{total_bytes / 1048576:.2f} MiB of files -> {PACK}")


def update_legacy_items() -> None:
    """Replace legacy pixel-art item icons (PokeAPI/pokeemerald) in the committed pack with
    official Champions Bag sprites from `.cache/web-assets/bulbagarden-champions/bag_sprites/`.
    """
    from PIL import Image
    bulba_bag = _bulbagarden_bag_index()
    if not bulba_bag:
        raise SystemExit(f"Bulbagarden bag sprite cache missing: {BULBAGARDEN_BAG_DIR}")
    manifest = json.loads((PACK / "manifest.json").read_text(encoding="utf-8"))
    files_dir = PACK / "files"
    legacy_providers = {PROVIDERS["pokeapi"]["provider"], PROVIDERS["pokeemerald"]["provider"]}
    by_slug = {slugify(name): name for name in dex_items()}
    stale: list[Path] = []
    updated = 0
    for asset in manifest["assets"]:
        if asset.get("kind") != "item":
            continue
        prov = (asset.get("provenance") or {}).get("provider", "")
        if prov not in legacy_providers:
            continue
        slug = asset["key"].split(":", 1)[1]
        canon = by_slug.get(slug)
        if not canon:
            raise SystemExit(f"Unknown dex item for slug: {slug}")
        hit = bulba_bag.get(canon.lower().replace("'", "").replace("-", " "))
        if not hit:
            raise SystemExit(f"Missing Champions Bag sprite in cache for: {canon}")
        with Image.open(hit["path"]) as im:
            im = im.convert("RGBA")
            if max(im.size) > 64:
                im = im.resize((64, 64), Image.LANCZOS)
            payload = _encode_bytes(im)
        old_rel = asset["files"]["dense"]["path"]
        new_rel, meta = _emit(payload, "items", f"{slug}.dense", files_dir)
        if new_rel != old_rel:
            stale.append(PACK / old_rel)
        asset["files"]["dense"] = {"path": new_rel, **meta}
        asset["provenance"] = {
            "provider": PROVIDERS["bulbagarden_bag"]["provider"],
            "source_url": hit["url"],
            "revision": hit["revision"],
            "retrieved_at": hit["retrieved_at"],
            "license": PROVIDERS["bulbagarden_bag"]["license"],
            "rights_note": PROVIDERS["bulbagarden_bag"]["rights_note"],
        }
        updated += 1
    for p in stale:
        if p.exists():
            p.unlink()
    manifest["generated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _write_manifest(manifest, files_dir)
    print(f"update-legacy-items: upgraded {updated} legacy pixel item(s) to Champions Bag sprites")


def _fetch_bulbagarden_bag(item_names: list[str]) -> None:
    """Download missing official Champions Bag sprites from Bulbagarden Archives into cache."""
    import urllib.parse
    import urllib.request

    if not item_names:
        return
    BULBAGARDEN_BAG_DIR.mkdir(parents=True, exist_ok=True)
    meta: dict[str, dict] = (
        json.loads(BULBAGARDEN_BAG_META.read_text(encoding="utf-8"))
        if BULBAGARDEN_BAG_META.is_file() else {}
    )
    ua = {"User-Agent": "pokemon-champion-workspace/1.0 (asset update)"}
    for idx in range(0, len(item_names), 50):
        batch = item_names[idx:idx + 50]
        titles = "|".join(f"File:Bag {name} Champs Sprite.png" for name in batch)
        api_url = "https://archives.bulbagarden.net/w/api.php?" + urllib.parse.urlencode({
            "action": "query",
            "titles": titles,
            "prop": "imageinfo",
            "iiprop": "url|sha1|timestamp|size",
            "format": "json",
        })
        req = urllib.request.Request(api_url, headers=ua)
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for page in (data.get("query") or {}).get("pages", {}).values():
            if "missing" in page or not page.get("imageinfo"):
                continue
            title = page["title"]
            ii = page["imageinfo"][0]
            fname = title.replace("File:", "").replace(" ", "_")
            dest = BULBAGARDEN_BAG_DIR / fname
            if not dest.is_file():
                dl = urllib.request.Request(ii["url"], headers=ua)
                with urllib.request.urlopen(dl, timeout=60) as r:
                    dest.write_bytes(r.read())
                print(f"  fetched {ii['url']}")
            meta[title] = {
                "url": ii["url"],
                "sha1": ii.get("sha1"),
                "timestamp": ii.get("timestamp"),
                "width": ii.get("width"),
                "height": ii.get("height"),
            }
    BULBAGARDEN_BAG_META.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _exo_remote_ref(canonical: str) -> dict:
    fname = exo_candidate(canonical)
    return {
        "source": "exo_remote",
        "path": EXO_MIRROR / EXO_REMOTE_REVISION / fname,
        "url": f"{EXO_RAW_BASE}/{fname}",
        "revision": EXO_REMOTE_REVISION,
        "retrieved_at": EXO_REMOTE_RETRIEVED_AT,
    }


def add_missing() -> None:
    """Incrementally add dex pokemon/items missing from the committed pack.

    Preserves all existing committed assets (so local machines without the darkstorm research
    checkout can still admit new regulation additions) while using the same encoder and
    canonical ordering as `build()`.
    """
    import urllib.request
    from PIL import Image

    manifest = json.loads((PACK / "manifest.json").read_text(encoding="utf-8"))
    files_dir = PACK / "files"
    existing_by_key = {a["key"]: a for a in manifest["assets"]}

    all_pokemon = dex_rows()
    all_items = dex_items()
    missing_pokemon_rows = [r for r in all_pokemon if f"pokemon:{slugify(r['canonical'])}" not in existing_by_key]
    missing_item_names = [n for n in all_items if f"item:{slugify(n)}" not in existing_by_key]

    if not missing_pokemon_rows and not missing_item_names:
        print("add-missing: pack already covers every dex pokemon and item")
        return

    # Resolve missing pokemon (darkstorm -> local exo -> PokeAPI pinned/base -> remote exo for new Megas)
    new_pokemon: dict[str, dict] = {}
    unmatched_pokemon: list[str] = []
    for row in missing_pokemon_rows:
        c = row["canonical"]
        if c in POKEAPI_ARTWORK_PREFERRED:
            new_pokemon[c] = {**_pokeapi_artwork_ref(POKEAPI_ARTWORK_PREFERRED[c]), "row": row}
            continue
        ds = FORMES / darkstorm_candidate(row)
        if ds.exists():
            new_pokemon[c] = {"source": "darkstorm", "path": ds, "row": row}
            continue
        if c in POKEAPI_POKEMON_IDS or c == (row["base_species"] or c):
            ident = POKEAPI_POKEMON_IDS.get(c, row["national_dex_no"])
            new_pokemon[c] = {**_pokeapi_artwork_ref(ident), "row": row}
            continue
        if c.startswith("Mega "):
            ex = EXO / exo_candidate(c)
            if ex.exists():
                new_pokemon[c] = {"source": "exo", "path": ex, "row": row}
            else:
                new_pokemon[c] = {**_exo_remote_ref(c), "row": row}
            continue
        unmatched_pokemon.append(c)

    # Fetch any missing official Champions Bag sprites from Bulbagarden Archives first
    bulba_bag = _bulbagarden_bag_index()
    need_bulba = [
        name for name in missing_item_names
        if name.lower().replace("'", "").replace("-", " ") not in bulba_bag
    ]
    if need_bulba:
        _fetch_bulbagarden_bag(need_bulba)
        bulba_bag = _bulbagarden_bag_index()

    new_items: dict[str, dict] = {}
    unmatched_items: list[str] = []
    for name in missing_item_names:
        fname = ITEM_OVERRIDES.get(name, f"{slugify(name)}.png")
        for src, d in (("darkstorm", ITEMS), ("darkstorm", ITEMS / "mega-stones"),
                       ("darkstorm", ITEMS / "misc"), ("curated", CURATED_ITEMS)):
            if (d / fname).exists():
                new_items[name] = {"source": src, "path": d / fname}
                break
        else:
            bnorm = name.lower().replace("'", "").replace("-", " ")
            if bnorm in bulba_bag:
                new_items[name] = bulba_bag[bnorm]
                continue
            if name in POKEAPI_ITEMS:
                new_items[name] = _pokeapi_ref("items", POKEAPI_ITEMS[name])
                continue
            community = POKEEMERALD_ITEM_FILES.get(name)
            community_path = POKEEMERALD / "graphics/items/icons" / str(community)
            if community and community_path.exists():
                new_items[name] = {"source": "pokeemerald", "path": community_path}
                continue
            unmatched_items.append(name)

    if unmatched_pokemon or unmatched_items:
        raise RuntimeError(
            f"add-missing unmatched dex entries: pokemon={unmatched_pokemon}, items={unmatched_items}"
        )

    # Download any missing cached files for PokeAPI and remote EXO
    fetch_pokeapi({"pokemon": new_pokemon, "items": new_items})
    for hit in new_pokemon.values():
        if hit.get("source") == "exo_remote" and not hit["path"].exists():
            hit["path"].parent.mkdir(parents=True, exist_ok=True)
            req = urllib.request.Request(hit["url"], headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                hit["path"].write_bytes(resp.read())
            print(f"  fetched {hit['url']}")

    stamps: dict[str, tuple[str, str]] = {}
    for src in ("darkstorm", "exo", "pokeemerald"):
        if any(h["source"] == src for h in [*new_pokemon.values(), *new_items.values()]):
            stamps[src] = _git_stamp(PROVIDERS[src]["dir"])

    def provenance(hit: dict) -> dict:
        src = hit["source"]
        if src == "exo_remote":
            return {
                "provider": PROVIDERS["exo"]["provider"],
                "source_url": PROVIDERS["exo"]["source_url"],
                "revision": hit["revision"],
                "retrieved_at": hit["retrieved_at"],
                "license": "Repository GPL-3.0; artwork rights with original owners.",
                "rights_note": RIGHTS_NOTE,
            }
        base = {k: PROVIDERS[src][k] for k in ("provider", "source_url")}
        if src == "bulbagarden_bag":
            return {
                "provider": PROVIDERS[src]["provider"],
                "source_url": hit["url"],
                "revision": hit["revision"],
                "retrieved_at": hit["retrieved_at"],
                "license": PROVIDERS[src]["license"],
                "rights_note": PROVIDERS[src]["rights_note"],
            }
        if src in ("pokeapi", "curated"):
            mtime = datetime.fromtimestamp(hit["path"].stat().st_mtime, tz=timezone.utc)
            extra = {"source_url": hit["url"], "revision": hit["revision"]} if src == "pokeapi" else {}
            return {**base, **extra, "retrieved_at": mtime.isoformat(timespec="seconds"),
                    "license": "Artwork rights with original owners.",
                    "rights_note": POKEAPI_RIGHTS_NOTE if src == "pokeapi" else RIGHTS_NOTE}
        rev, retrieved = stamps[src]
        return {**base, "revision": rev, "retrieved_at": retrieved,
                "license": PROVIDERS[src].get(
                    "license", "Repository GPL-3.0; artwork rights with original owners."),
                "rights_note": PROVIDERS[src].get("rights_note", RIGHTS_NOTE)}

    for canonical, hit in sorted(new_pokemon.items(), key=lambda kv: kv[0]):
        row = hit["row"]
        key = slugify(canonical)
        with Image.open(hit["path"]) as im:
            images = _encode_pokemon_images(im)
            card, dense = images["card"], images["dense"]
        card_path, card_meta = _emit(card, "pokemon", f"{key}.card", files_dir)
        dense_path, dense_meta = _emit(dense, "pokemon", f"{key}.dense", files_dir)
        existing_by_key[f"pokemon:{key}"] = {
            "key": f"pokemon:{key}", "kind": "pokemon",
            "national_dex": row["national_dex_no"], "form_key": key, "match": "exact",
            "files": {"card": {"path": card_path, **card_meta},
                      "dense": {"path": dense_path, **dense_meta}},
            "provenance": provenance(hit),
        }

    for name, hit in sorted(new_items.items()):
        key = slugify(name)
        with Image.open(hit["path"]) as im:
            im = _normalize_item_image(
                im, apply_pokeemerald_color_key=hit["source"] == "pokeemerald"
            )
            if max(im.size) > 64:
                im = im.resize((64, 64), Image.LANCZOS)
            payload = _encode_bytes(im)
        rel, meta = _emit(payload, "items", f"{key}.dense", files_dir)
        existing_by_key[f"item:{key}"] = {
            "key": f"item:{key}", "kind": "item", "match": "exact",
            "files": {"dense": {"path": rel, **meta}},
            "provenance": provenance(hit),
        }

    ordered_assets = [
        existing_by_key[f"pokemon:{slugify(r['canonical'])}"]
        for r in sorted(all_pokemon, key=lambda r: r["canonical"])
    ] + [
        existing_by_key[f"item:{slugify(name)}"]
        for name in sorted(all_items)
    ]
    manifest["assets"] = ordered_assets
    manifest["generated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _write_manifest(manifest, files_dir)
    print(f"add-missing: added {len(new_pokemon)} pokemon and {len(new_items)} items")


def repack() -> None:
    """Re-encode the committed pack in place, without the upstream sprite sources.

    Every pack file is a lossless encoding of the image `build()` held in memory, so re-opening
    one recovers exactly those pixels and re-encoding is byte-identical to what a full rebuild
    from sources emits. That makes this the supported way to change ENCODING without needing the
    research caches, and it keeps `build` and `repack` on one encoder by construction.
    """
    from PIL import Image
    manifest = json.loads((PACK / "manifest.json").read_text(encoding="utf-8"))
    files_dir = PACK / "files"
    stale: list[Path] = []
    converted = 0
    for asset in manifest["assets"]:
        rel_dir = "pokemon" if asset["kind"] == "pokemon" else "items"
        for role, entry in asset["files"].items():
            current = PACK / entry["path"]
            if not current.is_file():
                raise SystemExit(f"pack file missing, cannot repack: {entry['path']}")
            with Image.open(current) as im:
                normalized = _normalize_item_image(
                    im,
                    apply_pokeemerald_color_key=(
                        asset["key"] in POKEEMERALD_COLOR_KEY_ASSETS
                        and (asset.get("provenance") or {}).get("provider") == PROVIDERS["pokeemerald"]["provider"]
                    ),
                ) if asset["kind"] == "item" else im.convert("RGBA")
                payload = _encode_bytes(normalized)
            stem = f"{asset['key'].split(':', 1)[1]}.{role}"
            path, meta = _emit(payload, rel_dir, stem, files_dir)
            if path != entry["path"]:
                stale.append(current)
                converted += 1
            asset["files"][role] = {"path": path, **meta}
    for path in stale:
        path.unlink()
    manifest["generated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _write_manifest(manifest, files_dir)
    print(f"repack: {converted} file(s) re-encoded to {ENCODING['media_type']}")


def _dex_asset_names(path: Path) -> tuple[list[str], list[str]]:
    con = sqlite3.connect(path)
    try:
        pokemon = [str(row[0]) for row in con.execute(
            "select canonical from pokemon order by national_dex_no, canonical")]
        items = [str(row[0]) for row in con.execute(
            "select canonical from items order by canonical")]
    finally:
        con.close()
    return pokemon, items


def _validate_pack(
        dex_db: Path, manifest_bytes: bytes, schema_bytes: bytes,
        read_payload: Callable[[str], bytes], *, payload_paths: set[str] | None = None,
) -> dict[str, int]:
    """Validate one supplied dex/manifest/payload snapshot without consulting global paths."""
    import jsonschema

    manifest = json.loads(manifest_bytes)
    jsonschema.validate(manifest, json.loads(schema_bytes))
    pokemon, items = _dex_asset_names(dex_db)
    expected_list = ([f"pokemon:{slugify(name)}" for name in pokemon]
                     + [f"item:{slugify(name)}" for name in items])
    expected_counts = Counter(expected_list)
    slug_collisions = sorted(key for key, count in expected_counts.items() if count > 1)
    if slug_collisions:
        raise RuntimeError(f"dex canonical names collide after asset slugging: {slug_collisions[:10]}")
    expected = set(expected_list)
    assets = manifest.get("assets") or []
    keys = [row.get("key") for row in assets]
    key_counts = Counter(keys)
    duplicates = sorted(str(key) for key, count in key_counts.items() if count > 1)
    actual = {key for key in keys if isinstance(key, str)}
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    if duplicates or missing or extra:
        raise RuntimeError(
            f"asset pack/dex mismatch: missing={missing[:10]}, extra={extra[:10]}, "
            f"duplicates={duplicates[:10]}")
    referenced_paths: list[str] = []
    for asset in assets:
        kind = asset.get("kind")
        key = asset.get("key")
        if not isinstance(key, str) or not key.startswith(f"{kind}:"):
            raise RuntimeError(f"asset kind/key mismatch: {kind!r} / {key!r}")
        if asset.get("match") != "exact":
            raise RuntimeError(f"asset is not an exact canonical match: {key}")
        for role, meta in (asset.get("files") or {}).items():
            raw_path = str(meta.get("path") or "")
            posix = PurePosixPath(raw_path)
            if (not raw_path or "\\" in raw_path or posix.is_absolute() or ".." in posix.parts
                    or posix.as_posix() != raw_path or not posix.parts or posix.parts[0] != "files"):
                raise RuntimeError(f"asset path escapes pack: {key} {role}")
            referenced_paths.append(raw_path)
            try:
                payload = read_payload(raw_path)
            except (FileNotFoundError, subprocess.CalledProcessError) as exc:
                raise RuntimeError(f"asset payload missing: {key} {role}") from exc
            if hashlib.sha256(payload).hexdigest() != meta.get("sha256") or len(payload) != meta.get("bytes"):
                raise RuntimeError(f"asset payload digest/size mismatch: {key} {role}")
            if key in POKEEMERALD_COLOR_KEY_ASSETS and (asset.get("provenance") or {}).get("provider") == PROVIDERS["pokeemerald"]["provider"]:
                from PIL import Image
                with Image.open(io.BytesIO(payload)) as image:
                    pixels = list(image.convert("RGBA").getdata())
                if not any(pixel[3] == 0 for pixel in pixels):
                    raise RuntimeError(f"GBA item color key was not made transparent: {key} {role}")
                if any(pixel[:3] == POKEEMERALD_COLOR_KEY and pixel[3] != 0 for pixel in pixels):
                    raise RuntimeError(f"GBA item retains an opaque color-key pixel: {key} {role}")
    path_counts = Counter(referenced_paths)
    duplicate_paths = sorted(path for path, count in path_counts.items() if count > 1)
    if duplicate_paths:
        raise RuntimeError(f"asset payload paths are referenced more than once: {duplicate_paths[:10]}")
    if payload_paths is not None:
        referenced = set(referenced_paths)
        missing_payloads = sorted(referenced - payload_paths)
        orphan_payloads = sorted(payload_paths - referenced)
        if missing_payloads or orphan_payloads:
            raise RuntimeError(
                f"asset payload tree mismatch: missing={missing_payloads[:10]}, "
                f"orphan={orphan_payloads[:10]}")
    counts = {"pokemon": sum(a.get("kind") == "pokemon" for a in assets),
              "items": sum(a.get("kind") == "item" for a in assets)}
    if counts != {"pokemon": len(pokemon), "items": len(items)}:
        raise RuntimeError(f"asset kind counts do not match dex: {counts}")
    return counts


def validate_committed_pack() -> dict[str, int]:
    """Prove that the working-tree pack exactly covers the working-tree dex."""
    manifest_path = PACK / "manifest.json"
    if not DEX_DB.is_file() or not manifest_path.is_file() or not SCHEMA.is_file():
        raise RuntimeError("dex database, asset schema, or committed manifest is missing")
    payload_paths = {
        path.relative_to(PACK).as_posix()
        for path in (PACK / "files").rglob("*") if path.is_file()
    }
    counts = _validate_pack(
        DEX_DB, manifest_path.read_bytes(), SCHEMA.read_bytes(),
        lambda rel: (PACK / Path(*PurePosixPath(rel).parts)).read_bytes(),
        payload_paths=payload_paths,
    )
    print(f"asset pack valid: {counts['pokemon']} pokemon / {counts['items']} items")
    return counts


def validate_pack_at_ref(ref: str, *, root: Path = PROJECT_ROOT) -> dict[str, int | str]:
    """Validate dex, schema, manifest and payload tree from one exact Git commit."""
    root = root.resolve()
    commit = subprocess.run(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=root, check=True,
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ).stdout.strip()
    prefix = "frontend/assets/pack/"
    archive_bytes = subprocess.run(
        ["git", "archive", "--format=zip", "-0", commit, "--",
         ".agents/skills/pokemon-champions-dex/data/champions_dex.sqlite",
         "frontend/assets/asset-manifest.schema.json", "frontend/assets/pack"],
        cwd=root, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ).stdout
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        payload_paths = {
            name[len(prefix):] for name in archive.namelist()
            if name.startswith(f"{prefix}files/") and not name.endswith("/")
        }
        with tempfile.TemporaryDirectory(prefix="pc-asset-pack-") as temp_name:
            dex_db = Path(temp_name) / "champions_dex.sqlite"
            dex_db.write_bytes(archive.read(
                ".agents/skills/pokemon-champions-dex/data/champions_dex.sqlite"))
            counts = _validate_pack(
                dex_db,
                archive.read("frontend/assets/pack/manifest.json"),
                archive.read("frontend/assets/asset-manifest.schema.json"),
                lambda rel: archive.read(f"{prefix}{rel}"),
                payload_paths=payload_paths,
            )
    return {**counts, "commit": commit}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["report", "build", "add-missing", "repack", "update-legacy-items", "validate"])
    ap.add_argument("--ref", help="validate the exact Git commit instead of working-tree files")
    args = ap.parse_args()
    if args.command == "add-missing":
        add_missing()
        validate_committed_pack()
        return 0
    if args.command == "repack":
        repack()
        return 0
    if args.command == "update-legacy-items":
        update_legacy_items()
        validate_committed_pack()
        return 0
    if args.command == "validate":
        result = (validate_pack_at_ref(args.ref) if args.ref else validate_committed_pack())
        if args.ref:
            print(f"asset pack valid at {str(result['commit'])[:12]}: "
                  f"{result['pokemon']} pokemon / {result['items']} items")
        return 0
    for p in (DEX_DB, FORMES, ITEMS, EXO):
        if not p.exists():
            raise SystemExit(f"missing input: {p}")
    rec = reconcile()
    report(rec)
    if args.command == "build":
        fetch_pokeapi(rec)
        build(rec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
