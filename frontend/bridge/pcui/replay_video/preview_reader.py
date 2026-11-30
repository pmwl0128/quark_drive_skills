"""Team preview screen reader: format detection, player nickname binding, and opponent preview recognition.

Key official Pokémon Champions UI facts handled cleanly here:
  1. Left column (our side): shows 6 purple cards with name (possibly a custom nickname like
     `武灵潇`) + held item. Cross-matching held items & card order against `mineTeam` binds every
     custom nickname deterministically to its canonical species.
  2. Right column (opponent side): displays ONLY the 6 Pokemon sprites + type icons + gender
     (no species text). Recognition uses a pluggable strategy:
       - Explicit caller override (`foe_preview_override`), OR
       - Custom recognizer hook (`foe_recognizer`), OR
       - Default deterministic, zero-LLM template matcher (`preview_matcher.py` + `preview_templates.npz`:
         calibrated 18 type badges + gender icon filter + Shiny-invariant alpha-masked Sobel edge NCC), OR
       - Optional opt-in VLM fallback (`enable_vlm=True`, reusing `~/.pokemon-champions/pc.env`),
       - Always reconciled against species names actually observed on the battle HUD during play.
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Sequence

import cv2
import numpy as np

from . import layout
from .dex_lookup import VideoDex
from .ocr_backend import OcrBackend
from .preview_matcher import (
    match_preview_mine_sprites,
    recognize_foe_preview_deterministic,
    template_bank_available,
)
from .types import FormatId, PreviewInfo

OPENCODE_BASE_URL = "https://opencode.ai/inference/go/openai/v1"
OPENCODE_MODEL = "deepseek-v4.1-flash"
USER_AGENT = "QuarkDrive/1.0"


def _load_oc_config() -> dict[str, str]:
    cfg: dict[str, str] = {}
    env_file = Path.home() / ".pokemon-champions" / "pc.env"
    if env_file.is_file():
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    for k in ("PCUI_OC_API_KEY", "PCUI_OC_BASE_URL", "PCUI_OC_MODEL"):
        ev = os.environ.get(k, "").strip()
        if ev:
            cfg[k] = ev
    return {
        "api_key": cfg.get("PCUI_OC_API_KEY", "").strip(),
        "base_url": (cfg.get("PCUI_OC_BASE_URL") or OPENCODE_BASE_URL).strip().rstrip("/"),
        "model": (cfg.get("PCUI_OC_MODEL") or OPENCODE_MODEL).strip(),
    }


def _load_oc_api_key() -> str:
    return _load_oc_config()["api_key"]


def detect_preview_format(frame: np.ndarray, ocr: OcrBackend, default_fmt: FormatId | None = None) -> FormatId:
    hdr = ocr.read_white_outlined_text(layout.PREVIEW_HEADER.slice_frame(frame), min_conf=0.45)
    prompt = ocr.read_white_outlined_text(layout.PREVIEW_PROMPT.slice_frame(frame), min_conf=0.45)
    combined = f"{hdr} {prompt}"
    if "双打" in combined or "雙打" in combined or "4只" in combined or "4隻" in combined or "double" in combined.lower():
        return "double"
    if "单打" in combined or "單打" in combined or "3只" in combined or "3隻" in combined or "single" in combined.lower():
        return "single"
    return default_fmt or "double"


def bind_mine_nicknames(
    frame: np.ndarray,
    *,
    mine_team: list[dict[str, Any]],
    ocr: OcrBackend,
    dex: VideoDex,
) -> tuple[dict[str, str], list[str]]:
    """Read the 6 left-column preview cards and map any custom nicknames to canonical species.

    Uses deterministic menu-sprite matching first (zero item OCR needed, immune to nicknames and
    foreign text), reading only the name label to record any custom player nickname for captions.
    """
    nicknames: dict[str, str] = {}
    slot_species: list[str] = []

    team_species = [dex.resolve_pokemon(str(m.get("species", ""))) or str(m.get("species", "")) for m in mine_team]
    team_items = [dex.resolve_item(str(m.get("item", ""))) if m.get("item") else None for m in mine_team]
    sprite_bound = match_preview_mine_sprites(frame, team_species) if template_bank_available() else [None] * 6
    used_indices: set[int] = set()

    for idx, rect in enumerate(layout.PREVIEW_MINE_CARDS):
        card = rect.slice_frame(frame)
        ch, cw = card.shape[:2]
        name_crop = card[int(ch * 0.08):int(ch * 0.48), int(cw * 0.08):int(cw * 0.66)]
        raw_name = ocr.read_text(name_crop, min_conf=0.45, upscale=1.6, join="", single_line=True)

        matched_idx: int | None = None
        # 0. Primary: deterministic menu-sprite binding (zero item OCR, 100% nickname-proof!)
        sp_sprite = sprite_bound[idx] if idx < len(sprite_bound) else None
        if sp_sprite:
            for i, sp in enumerate(team_species):
                if sp == sp_sprite and i not in used_indices:
                    matched_idx = i
                    break
        # 1. Fallback: direct species match against mineTeam
        if matched_idx is None and raw_name:
            sp_direct = dex.resolve_pokemon(raw_name, roster=team_species)
            if sp_direct:
                for i, sp in enumerate(team_species):
                    if sp == sp_direct and i not in used_indices:
                        matched_idx = i
                        break
        # 2. Fallback: match via unique held item (only runs OCR on item crop if sprite & name missed!)
        if matched_idx is None:
            item_crop = card[int(ch * 0.50):int(ch * 0.92), int(cw * 0.16):int(cw * 0.72)]
            raw_item = ocr.read_text(item_crop, min_conf=0.45, upscale=1.6, join="", single_line=True)
            if raw_item:
                it_canon = dex.resolve_item(raw_item)
                if it_canon:
                    for i, it in enumerate(team_items):
                        if it == it_canon and i not in used_indices:
                            matched_idx = i
                            break
        # 3. Positional fallback (official team preview preserves registered team slot order)
        if matched_idx is None and idx < len(team_species) and idx not in used_indices:
            matched_idx = idx

        if matched_idx is not None:
            used_indices.add(matched_idx)
            canon = team_species[matched_idx]
            slot_species.append(canon)
            if raw_name:
                nicknames[raw_name] = canon
            # Always register canonical Chinese HUD short label as well
            nicknames[dex.base_zh_label(canon)] = canon

    return nicknames, slot_species


def _extract_json_pokemon_list(text: str) -> list[str] | None:
    if not text:
        return None
    matches = list(re.finditer(r"\{[^{}]*\"pokemon\"[\s\S]*?\}", text))
    for m in reversed(matches):
        try:
            parsed = json.loads(m.group(0))
            raw_list = parsed.get("pokemon")
            if isinstance(raw_list, list) and raw_list:
                return [str(x) for x in raw_list]
        except ValueError:
            continue
    m_any = re.search(r"\{[\s\S]*\}", text)
    if m_any:
        try:
            parsed = json.loads(m_any.group(0))
            raw_list = parsed.get("pokemon")
            if isinstance(raw_list, list) and raw_list:
                return [str(x) for x in raw_list]
        except ValueError:
            pass
    return None


def recognize_foe_preview_via_vlm(
    frame: np.ndarray,
    *,
    dex: VideoDex,
    api_key: str | None = None,
    timeout: float = 75.0,
) -> tuple[list[str], list[str]]:
    """Recognize the 6 opponent preview sprite cards in a single lightweight VLM call.

    Returns `(resolved_canonical_species_list, warnings)`. Gracefully returns `([], [warning])`
    if no API key is configured or the request fails.
    """
    oc = _load_oc_config()
    key = (api_key or oc["api_key"]).strip()
    if not key:
        return [], ["foe_preview_vlm_unconfigured"]

    # Build a crisp labeled 1x6 enlarged sheet of the 6 opponent preview cards
    crops: list[np.ndarray] = []
    for idx, rect in enumerate(layout.PREVIEW_FOE_CARDS, start=1):
        c = rect.slice_frame(frame)
        c = cv2.resize(c, (360, 148), interpolation=cv2.INTER_CUBIC)
        cv2.rectangle(c, (0, 0), (36, 32), (20, 20, 20), -1)
        cv2.putText(c, str(idx), (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.85, (0, 255, 255), 2)
        crops.append(c)
    sheet = np.vstack(crops)
    ok, buf = cv2.imencode(".jpg", sheet, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
    if not ok:
        return [], ["foe_preview_encode_failed"]
    b64 = base64.b64encode(buf.tobytes()).decode("ascii")

    prompt = (
        "Identify the 6 opponent Pokémon cards numbered 1 to 6 top-to-bottom from Pokémon Champions.\n"
        "Use BOTH the sprite (note some may be Shiny) AND the colored type icon(s) + gender icon on each card "
        "(e.g. Electric+Fire oven = Rotom-Heat, Electric+Water = Rotom-Wash, Dark+Ghost purple gem eyes = Sableye, "
        "Water+Dark = Samurott-Hisui, Ice+Fairy = Ninetales-Alola, Flying+Steel bird = Corviknight, "
        "pure Normal rabbit = Lopunny, Psychic+Fairy = Gardevoir).\n"
        'Return ONLY valid JSON using official English Pokémon Showdown species names (including form suffixes like Rotom-Heat, Samurott-Hisui, Ninetales-Alola): '
        '{"pokemon": ["Name1", "Name2", "Name3", "Name4", "Name5", "Name6"]}'
    )

    last_err: str | None = None
    for effort, max_toks in (("low", 8192), ("medium", 8192)):
        payload = {
            "model": oc["model"],
            "stream": False,
            "max_tokens": max_toks,
            "thinking": {"type": "enabled"},
            "reasoning_effort": effort,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    ],
                }
            ],
        }
        req = urllib.request.Request(
            f"{oc['base_url']}/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
                "x-opencode-session": f"qd-replay-preview-{int(time.time())}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                doc = json.loads(resp.read().decode("utf-8"))
            msg = (doc.get("choices") or [{}])[0].get("message") or {}
            content = str(msg.get("content") or "")
            raw_list = _extract_json_pokemon_list(content)
            if raw_list is None:
                reasoning = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
                raw_list = _extract_json_pokemon_list(reasoning)
            if raw_list is None:
                last_err = f"foe_preview_vlm_non_json({effort}): {content[:120]}"
                continue
            resolved: list[str] = []
            warns: list[str] = []
            for idx, item in enumerate(raw_list[:6], start=1):
                can = dex.resolve_pokemon(str(item), min_fuzzy=0.72)
                if can:
                    resolved.append(can)
                else:
                    warns.append(f"foe_preview_unresolved_slot_{idx}: {item!r}")
            return resolved, warns
        except TimeoutError as exc:
            last_err = f"foe_preview_vlm_timeout({effort}): {exc}"
            continue
        except (urllib.error.URLError, ValueError, KeyError) as exc:
            last_err = f"foe_preview_vlm_error({effort}): {exc}"
            if "timed out" in str(exc).lower():
                continue
            break

    return [], [last_err or "foe_preview_vlm_empty"]


def read_preview_screen(
    frame: np.ndarray,
    *,
    timestamp: float,
    mine_team: list[dict[str, Any]],
    ocr: OcrBackend,
    dex: VideoDex,
    default_format: FormatId | None = None,
    foe_frames: Sequence[np.ndarray] | None = None,
    foe_preview_override: list[str] | None = None,
    foe_recognizer: Callable[[np.ndarray, VideoDex], tuple[list[str], list[str]]] | None = None,
    enable_vlm: bool = False,
) -> PreviewInfo:
    fmt = detect_preview_format(frame, ocr, default_fmt=default_format)
    nicknames, slot_species = bind_mine_nicknames(frame, mine_team=mine_team, ocr=ocr, dex=dex)
    trainer_raw = ocr.read_text(
        layout.PREVIEW_MINE_TRAINER.slice_frame(frame),
        min_conf=0.45,
        upscale=1.6,
        join="",
        lang="ch",
        single_line=True,
    )
    warnings: list[str] = []

    if foe_preview_override:
        foe_list = [dex.resolve_pokemon(s) or s for s in foe_preview_override]
        source = "caller_override"
    elif foe_recognizer is not None:
        foe_list, w = foe_recognizer(frame, dex)
        warnings.extend(w)
        source = "custom_recognizer"
    elif template_bank_available():
        foe_list, w = recognize_foe_preview_deterministic(foe_frames if foe_frames else frame)
        warnings.extend(w)
        source = "deterministic" if len(foe_list) == 6 else "deterministic_partial"
        if enable_vlm and len(foe_list) < 6:
            vlm_list, vw = recognize_foe_preview_via_vlm(frame, dex=dex)
            warnings.extend(vw)
            if len(vlm_list) > len(foe_list):
                foe_list = vlm_list
                source = "vlm_fallback"
    elif enable_vlm:
        foe_list, w = recognize_foe_preview_via_vlm(frame, dex=dex)
        warnings.extend(w)
        source = "vlm" if len(foe_list) >= 4 else "vlm_partial"
    else:
        foe_list = []
        source = "deferred_to_battle_hud"

    return PreviewInfo(
        format=fmt,
        timestamp=timestamp,
        mine_nicknames=nicknames,
        mine_slot_species=slot_species,
        foe_preview=foe_list,
        foe_preview_source=source,
        mine_trainer_name=trainer_raw.strip(),
        warnings=warnings,
    )
