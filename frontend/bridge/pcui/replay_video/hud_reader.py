"""Official 16:9 Pokémon Champions main-perspective scene & HUD reader.

Extracts:
  - Scene classification (`team_preview`, `command_phase`, `action_phase`, `battle_end`)
  - Exact player HP (`current / max`), name, and status for `mine_a` / `mine_b`
  - Official opponent floored HP percentage (`0..100`) and exact bar color (`green`/`yellow`/`red`),
    name, and status for `foe_a` / `foe_b`
  - Top field/weather/screen status banner during command phase
  - Works uniformly on both command-phase persistent HUD and action-phase pop-out HP cards.
"""
from __future__ import annotations

import re
from typing import Any, Sequence

import cv2
import numpy as np

from . import layout
from .hud_matcher import (
    detect_status_badge,
    read_exact_hp_deterministic,
    read_move_menu_pp,
    read_percent_hp_deterministic,
    read_pokeballs_alive,
    read_top_banner_counter,
)
from .ocr_backend import OcrBackend, segment_white_text_lines_with_boxes
from .preview_matcher import match_hud_slot_sprite, template_bank_available
from .types import FormatId, HpBarColor, HudSlotReading, HudSnapshot, SceneKind

_EXACT_HP_RE = re.compile(r"(\d{1,3})\s*/\s*(\d{2,3})")
_PCT_HP_RE = re.compile(r"(\d{1,3})\s*%?")


def classify_scene(frame: np.ndarray, *, allow_team_preview: bool = True) -> SceneKind:
    """Fast stride-sampled pure-CV scene detector (~0.25 ms/frame) for official 16:9 Champions gameplay."""
    # 1. Command phase: covers BOTH the top-level 战斗/宝可梦 wheel (lime ~0.05..0.09, purple ~0.10..0.12)
    #    AND the 4-move submenu (lime ~0.06..0.09, purple ~0.35..0.42), always gated by at least one
    #    mine HUD card AND one foe HUD card present (blocks send-out cutscene / attack VFX false positives).
    rm = layout.COMMAND_RIGHT_MENU.slice_frame(frame)[::4, ::4]
    hsv_r = cv2.cvtColor(rm, cv2.COLOR_BGR2HSV)
    lime = float(((hsv_r[:, :, 0] >= 24) & (hsv_r[:, :, 0] <= 52) & (hsv_r[:, :, 1] > 130) & (hsv_r[:, :, 2] > 175)).mean())
    purple = float(((hsv_r[:, :, 0] >= 102) & (hsv_r[:, :, 0] <= 148) & (hsv_r[:, :, 1] > 75) & (hsv_r[:, :, 2] > 75)).mean())
    if lime > 0.035 and purple > 0.085:
        has_mine_hud = (
            is_slot_card_present(frame, layout.MINE_SLOTS["mine_a"], "mine")
            or is_slot_card_present(frame, layout.MINE_SLOTS["mine_b"], "mine")
        )
        has_foe_hud = (
            is_slot_card_present(frame, layout._FOE_RIGHT_CARD, "foe")
            or is_slot_card_present(frame, layout._FOE_LEFT_CARD, "foe")
        )
        if has_mine_hud and has_foe_hud:
            return "command_phase"

    # 2. Team preview vs in-battle switch/status overlay:
    #    Both have purple cards on the left and crimson cards on the right; stride-4 subsampling cuts
    #    HSV cost by 16x while keeping fraction accuracy within 0.005.
    left_col = layout.PREVIEW_MINE_LIST.slice_frame(frame)[::4, ::4]
    hsv_l = cv2.cvtColor(left_col, cv2.COLOR_BGR2HSV)
    left_purple = float(((hsv_l[:, :, 0] >= 102) & (hsv_l[:, :, 0] <= 148) & (hsv_l[:, :, 1] > 60) & (hsv_l[:, :, 2] > 80)).mean())
    if left_purple > 0.25:
        right_col = layout.PREVIEW_FOE_LIST.slice_frame(frame)[::4, ::4]
        hsv_rf = cv2.cvtColor(right_col, cv2.COLOR_BGR2HSV)
        right_crimson = float((((hsv_rf[:, :, 0] >= 155) | (hsv_rf[:, :, 0] <= 12)) & (hsv_rf[:, :, 1] > 90) & (hsv_rf[:, :, 2] > 70)).mean())
        if right_crimson > 0.25:
            if allow_team_preview:
                return "team_preview"
            return "battle_overlay"

    # 3. Default to action phase (further refined by HUD/message presence downstream)
    return "action_phase"


def is_slot_card_present(frame: np.ndarray, card_layout: layout.SlotCardLayout, side: str) -> bool:
    """Detect whether a persistent or pop-out HP card is currently rendered in this slot."""
    name_roi = card_layout.name.slice_frame(frame)[::2, ::2]
    hsv = cv2.cvtColor(name_roi, cv2.COLOR_BGR2HSV)
    if side == "mine":
        # Player HUD header is bright periwinkle/indigo-purple (H in 105..142, S > 55, V > 90)
        bg = float(((hsv[:, :, 0] >= 102) & (hsv[:, :, 0] <= 145) & (hsv[:, :, 1] > 55) & (hsv[:, :, 2] > 90)).mean())
        return bg > 0.30
    else:
        # Opponent HUD header is magenta/crimson (H in 152..179 or 0..10, S > 75, V > 90)
        bg = float((((hsv[:, :, 0] >= 150) | (hsv[:, :, 0] <= 10)) & (hsv[:, :, 1] > 75) & (hsv[:, :, 2] > 90)).mean())
        return bg > 0.30


def classify_hp_bar_color(bar_bgr: np.ndarray) -> tuple[HpBarColor | None, float]:
    """Read official HP bar color (`green` / `yellow` / `red`) and approximate fill fraction.

    Returns `(color, fill_ratio)`. Returns `(None, 0.0)` when the bar is completely empty (0% / fainted).
    """
    if bar_bgr is None or bar_bgr.size == 0:
        return None, 0.0
    hsv = cv2.cvtColor(bar_bgr, cv2.COLOR_BGR2HSV)
    h, s, v = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    sat_bright = (s >= 115) & (v >= 135)
    # Official Champions HP bar colors:
    #   green : bright lime-green (H ~ 33..78)
    #   yellow: warm amber-yellow (H ~ 16..32)
    #   red   : vivid crimson-red (H ~ 0..15 or 166..180)
    green_mask = sat_bright & (h >= 33) & (h <= 78)
    yellow_mask = sat_bright & (h >= 16) & (h <= 32)
    red_mask = sat_bright & ((h <= 15) | (h >= 166))

    # Measure column coverage along the bar width
    g_cols = float((green_mask.mean(axis=0) > 0.25).mean())
    y_cols = float((yellow_mask.mean(axis=0) > 0.25).mean())
    r_cols = float((red_mask.mean(axis=0) > 0.25).mean())

    best_color: HpBarColor | None = None
    best_fill = 0.0
    for cname, ratio in (("green", g_cols), ("yellow", y_cols), ("red", r_cols)):
        if ratio > best_fill:
            best_fill = ratio
            best_color = cname
    if best_fill < 0.015:
        return None, 0.0
    return best_color, best_fill


def _exact_hp_consistent_with_bar(
    cur: int,
    mx: int,
    bar_color: HpBarColor | None,
    fill_ratio: float,
) -> bool:
    """Reject glaring exact-HP OCR glitches that contradict the official HP bar color/fill."""
    if mx <= 0 or not (0 <= cur <= mx):
        return False
    frac = cur / mx
    if cur == 0 and bar_color is not None and fill_ratio > 0.08:
        return False
    if bar_color == "green":
        if frac <= 0.45:
            return False
        if fill_ratio >= 0.85 and frac < 0.70:
            return False
    elif bar_color == "yellow":
        if frac > 0.60 or frac <= 0.12:
            return False
    elif bar_color == "red":
        if frac > 0.30:
            return False
    return True


def _parse_exact_hp(
    text: str,
    *,
    known_max_hps: set[int] | None = None,
    bar_color: HpBarColor | None = None,
    fill_ratio: float = 0.0,
    strict_bar_check: bool = False,
) -> tuple[int | None, int | None]:
    cleaned = text.replace("O", "0").replace("o", "0").replace("l", "1").replace("I", "1")
    cleaned = cleaned.replace("\\", "/").replace("|", "/")
    m = _EXACT_HP_RE.search(cleaned)
    if m:
        cur, mx = int(m.group(1)), int(m.group(2))
        if 0 <= cur <= mx <= 999 and (not known_max_hps or mx in known_max_hps):
            # Explicit `cur/mx` on raw un-thresholded OCR is reliable even when command-phase
            # lime-green selection highlight bleeds into the `hp_bar` ROI (e.g. 49/175 yellow, 33/171 red).
            if not strict_bar_check or _exact_hp_consistent_with_bar(cur, mx, bar_color, fill_ratio):
                return cur, mx
    # Handle "/1" collapsed into "n" / "h" (e.g. "171n71" -> 171 / 171) or space-separated numbers
    nums = [int(x) for x in re.findall(r"\d+", cleaned)]
    if len(nums) >= 2:
        cur, mx = nums[0], nums[1]
        if (
            0 <= cur <= mx <= 999
            and (not known_max_hps or mx in known_max_hps)
            and _exact_hp_consistent_with_bar(cur, mx, bar_color, fill_ratio)
        ):
            return cur, mx
        if known_max_hps:
            tail_s = str(mx)
            for kmx in sorted(known_max_hps, reverse=True):
                if (
                    str(kmx).endswith(tail_s)
                    and len(tail_s) >= 2
                    and 0 <= cur <= kmx
                    and _exact_hp_consistent_with_bar(cur, kmx, bar_color, fill_ratio)
                ):
                    return cur, kmx
    if known_max_hps and len(nums) == 1:
        s = str(nums[0])
        for mx in sorted(known_max_hps, reverse=True):
            ms = str(mx)
            if s.endswith(ms) and len(s) > len(ms):
                prefix = s[: -len(ms)]
                # Handle stray separator digit like '7' or '1' between cur and max
                for cand_prefix in (prefix, prefix[:-1] if len(prefix) > 1 and prefix[-1] in ("1", "7") else ""):
                    if cand_prefix.isdigit():
                        cur = int(cand_prefix)
                        if 0 <= cur <= mx and _exact_hp_consistent_with_bar(cur, mx, bar_color, fill_ratio):
                            return cur, mx
    return None, None


def _parse_percent_hp(text: str, bar_color: HpBarColor | None, fill_ratio: float) -> int | None:
    cleaned = text.replace("O", "0").replace("o", "0").replace("l", "1").replace("I", "1")
    cleaned = cleaned.replace("％", "%")
    m = _PCT_HP_RE.search(cleaned)
    if m:
        val = int(m.group(1))
        if 0 <= val <= 100:
            # Sanity check against bar color to reject glaring OCR glitches (e.g. 100 misread as 10)
            if val == 0 and bar_color is not None and fill_ratio > 0.05:
                return None
            if val > 50 and bar_color == "red":
                return None
            if val <= 20 and val > 0 and bar_color == "green" and fill_ratio > 0.55:
                return None
            return val
    return None


def _slot_thumb(img: np.ndarray, size: tuple[int, int] = (48, 14)) -> np.ndarray:
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    return cv2.resize(gray, size, interpolation=cv2.INTER_AREA).astype(np.float32)


def read_slot_card(
    frame: np.ndarray,
    *,
    slot: str,
    side: str,
    card_layout: layout.SlotCardLayout,
    ocr: OcrBackend,
    known_max_hps: set[int] | None = None,
    read_name: bool = True,
    read_status: bool = True,
    roster_species: Sequence[str] | None = None,
    name_cache: dict[str, tuple[np.ndarray, str]] | None = None,
    sprite_cache: dict[str, tuple[np.ndarray, str | None, str | None, float]] | None = None,
) -> HudSlotReading:
    if not is_slot_card_present(frame, card_layout, side):
        return HudSlotReading(slot=slot, side=side, present=False)  # type: ignore[arg-type]

    canon_sp: str | None = None
    sprite_form: str | None = None
    sprite_score: float = 0.0
    sprite_locked = False
    if roster_species and template_bank_available():
        icon_roi = card_layout.icon.slice_frame(frame)
        used_sc = False
        if sprite_cache is not None and icon_roi is not None and icon_roi.size > 0:
            ith = _slot_thumb(icon_roi, (24, 24))
            sc_cached = sprite_cache.get(slot)
            if sc_cached is not None and sc_cached[1] and float(np.abs(ith - sc_cached[0]).mean()) < 4.5:
                canon_sp, sprite_form, sprite_score = sc_cached[1], sc_cached[2], sc_cached[3]
                sprite_locked = True
                used_sc = True
        if not used_sc:
            sm = match_hud_slot_sprite(frame, card_layout.icon, roster_species, is_mine=(side == "mine"))
            if sm.base_species and (sm.score >= 0.48) and (sm.margin >= 0.04 or len(roster_species) == 1):
                canon_sp = sm.base_species
                sprite_form = sm.form
                sprite_score = sm.score
                sprite_locked = True
                if sprite_cache is not None and icon_roi is not None and icon_roi.size > 0:
                    sprite_cache[slot] = (_slot_thumb(icon_roi, (24, 24)), canon_sp, sprite_form, sprite_score)

    name_txt = ""
    # Skip name OCR completely whenever the HUD menu sprite confidently locked species + form!
    if read_name and not sprite_locked:
        name_roi = card_layout.name.slice_frame(frame)
        used_cache = False
        if name_cache is not None:
            th = _slot_thumb(name_roi, (48, 14))
            cached = name_cache.get(slot)
            if cached is not None and cached[1] and float(np.abs(th - cached[0]).mean()) < 3.2:
                name_txt = cached[1]
                used_cache = True
            if not used_cache:
                name_txt = ocr.read_text(name_roi, min_conf=0.45, upscale=1.6, join="", lang="ch", single_line=True)
                if name_txt:
                    name_cache[slot] = (th, name_txt)
        else:
            name_txt = ocr.read_text(name_roi, min_conf=0.45, upscale=1.6, join="", lang="ch", single_line=True)

    status_val: str | None = None
    if read_status:
        status_val, _ = detect_status_badge(frame, card_layout)

    bar_color, fill_ratio = classify_hp_bar_color(card_layout.hp_bar.slice_frame(frame))
    hp_roi = card_layout.hp_text.slice_frame(frame)
    hp_hsv = cv2.cvtColor(hp_roi, cv2.COLOR_BGR2HSV)
    hp_white_px = int(((hp_hsv[:, :, 2] >= 180) & (hp_hsv[:, :, 1] <= 68)).sum())

    if side == "mine":
        # Fast zero-OCR deterministic template reader first; falls back to OCR only when white strokes exist.
        cur, mx, d_conf = read_exact_hp_deterministic(hp_roi, known_max_hps=known_max_hps)
        if cur is not None and mx is not None:
            if cur == 0 and bar_color is not None and fill_ratio > 0.08:
                cur, mx = None, None
        if (cur is None or mx is None) and hp_white_px >= 18:
            hp_raw = ocr.read_text(hp_roi, min_conf=0.40, upscale=2.2, join=" ", lang="en", single_line=True)
            cur, mx = _parse_exact_hp(
                hp_raw, known_max_hps=known_max_hps, bar_color=bar_color, fill_ratio=fill_ratio, strict_bar_check=False
            )
            if cur is None and mx is None:
                gray = cv2.cvtColor(hp_roi, cv2.COLOR_BGR2GRAY)
                _, th = cv2.threshold(gray, 165, 255, cv2.THRESH_BINARY)
                hp_raw2 = ocr.read_text(
                    cv2.cvtColor(th, cv2.COLOR_GRAY2BGR),
                    min_conf=0.35, upscale=2.4, join=" ", lang="en", single_line=True,
                )
                cur, mx = _parse_exact_hp(
                    hp_raw2, known_max_hps=known_max_hps, bar_color=bar_color, fill_ratio=fill_ratio, strict_bar_check=True
                )
        return HudSlotReading(
            slot=slot,
            side="mine",
            present=True,
            raw_name=name_txt,
            canonical_species=canon_sp,
            sprite_form=sprite_form,
            sprite_score=sprite_score,
            hp_current=cur,
            hp_max=mx,
            hp_color=bar_color,
            status=status_val,
            confidence=0.95 if (cur is not None and mx is not None) else 0.4,
        )
    else:
        pct, d_conf = read_percent_hp_deterministic(hp_roi)
        if pct is not None:
            if (
                (pct == 0 and bar_color is not None and fill_ratio > 0.05)
                or (pct > 50 and bar_color == "red")
                or (0 < pct <= 20 and bar_color == "green" and fill_ratio > 0.55)
            ):
                pct = None
        if pct is None and hp_white_px >= 14:
            hp_raw = ocr.read_text(hp_roi, min_conf=0.40, upscale=2.2, join=" ", lang="en", single_line=True)
            pct = _parse_percent_hp(hp_raw, bar_color, fill_ratio)
            if pct is None:
                gray = cv2.cvtColor(hp_roi, cv2.COLOR_BGR2GRAY)
                _, th = cv2.threshold(gray, 165, 255, cv2.THRESH_BINARY)
                hp_raw2 = ocr.read_text(
                    cv2.cvtColor(th, cv2.COLOR_GRAY2BGR),
                    min_conf=0.35, upscale=2.4, join=" ", lang="en", single_line=True,
                )
                pct = _parse_percent_hp(hp_raw2, bar_color, fill_ratio)
            if pct is None and bar_color is None and fill_ratio == 0.0 and ("0" in hp_raw):
                pct = 0
        return HudSlotReading(
            slot=slot,
            side="foe",
            present=True,
            raw_name=name_txt,
            canonical_species=canon_sp,
            sprite_form=sprite_form,
            sprite_score=sprite_score,
            hp_percent=pct,
            hp_color=bar_color if pct != 0 else None,
            status=status_val,
            confidence=0.95 if pct is not None else 0.4,
        )


def read_top_field_banner_entry(
    frame: np.ndarray,
    *,
    ocr: OcrBackend,
    banner_cache: dict[str, Any] | None = None,
) -> tuple[str, tuple[int, int] | None]:
    """Read tight left top-banner label + deterministic right `X/Y` turn counter (~0.3 ms when absent).

    Splits `TOP_FIELD_BANNER` into `TOP_FIELD_LABEL` (left 176x28 px) and `TOP_FIELD_COUNTER`
    (right 54x28 px), completely excluding middle blank space and vertical stadium LED strips.
    """
    cur_t, max_t, c_conf = read_top_banner_counter(frame)
    turns: tuple[int, int] | None = (cur_t, max_t) if (cur_t is not None and max_t is not None) else None

    lbl_roi = layout.TOP_FIELD_LABEL.slice_frame(frame)
    crops, wmask, boxes = segment_white_text_lines_with_boxes(
        lbl_roi, min_row_pixels=4, min_line_height=8, max_line_height=28, suppress_bg=True
    )
    lh, lw = lbl_roi.shape[:2]
    valid_crop: np.ndarray | None = None
    for crop_i, (by0, by1, bx0, bx1) in zip(crops, boxes):
        bh = by1 - by0
        bw = bx1 - bx0
        if 10 <= bh <= 26 and bw >= 24 and bx0 <= int(0.18 * lw):
            # When no deterministic X/Y counter matched, require dark outline around left label
            # to reject stadium lights or arena banners.
            if turns is None:
                sub_m = np.zeros_like(wmask)
                sub_m[by0:by1, bx0:bx1 + 1] = wmask[by0:by1, bx0:bx1 + 1]
                ring = cv2.dilate(sub_m, np.ones((5, 5), np.uint8), iterations=1) & (1 - sub_m)
                if int(ring.sum()) <= 0:
                    continue
                v_ch = cv2.cvtColor(lbl_roi, cv2.COLOR_BGR2HSV)[:, :, 2]
                if float((v_ch[ring > 0] <= 125).mean()) < 0.12:
                    continue
            valid_crop = crop_i
            break

    if valid_crop is None:
        if banner_cache is not None:
            banner_cache["thumb"] = None
            banner_cache["text"] = ""
        return "", turns

    if banner_cache is not None:
        b_th = cv2.resize(wmask * 255, (48, 12), interpolation=cv2.INTER_AREA).astype(np.float32)
        prev_th = banner_cache.get("thumb")
        if prev_th is not None and float(np.abs(b_th - prev_th).mean()) < 2.2:
            return str(banner_cache.get("text") or ""), turns
        rows = ocr.rec_lines([valid_crop], lang="ch", min_conf=0.48)
        top = " ".join(t for t, _ in rows).strip()
        banner_cache["thumb"] = b_th
        banner_cache["text"] = top
        return top, turns

    rows = ocr.rec_lines([valid_crop], lang="ch", min_conf=0.48)
    return " ".join(t for t, _ in rows).strip(), turns


def read_hud_snapshot(
    frame: np.ndarray,
    *,
    timestamp: float,
    fmt: FormatId,
    ocr: OcrBackend,
    known_max_hps: set[int] | None = None,
    read_top_banner: bool = False,
    read_pp: bool = True,
    read_balls: bool = True,
    mine_roster: Sequence[str] | None = None,
    foe_roster: Sequence[str] | None = None,
    name_cache: dict[str, tuple[np.ndarray, str]] | None = None,
    sprite_cache: dict[str, tuple[np.ndarray, str | None, str | None, float]] | None = None,
    banner_cache: dict[str, Any] | None = None,
    scene: SceneKind | None = None,
) -> HudSnapshot:
    eff_scene = scene or classify_scene(frame, allow_team_preview=False)
    slots: dict[str, HudSlotReading] = {}
    for slot, cl in layout.all_slots_for(fmt).items():
        side = "mine" if slot.startswith("mine_") else "foe"
        slots[slot] = read_slot_card(
            frame,
            slot=slot,
            side=side,
            card_layout=cl,
            ocr=ocr,
            known_max_hps=known_max_hps,
            roster_species=mine_roster if side == "mine" else foe_roster,
            name_cache=name_cache,
            sprite_cache=sprite_cache,
        )
    top = ""
    top_turns: tuple[int, int] | None = None
    top_banners: list[tuple[str, tuple[int, int] | None]] = []
    if read_top_banner or eff_scene == "command_phase":
        top, top_turns = read_top_field_banner_entry(frame, ocr=ocr, banner_cache=banner_cache)
        if top:
            top_banners.append((top, top_turns))

    mine_balls: int | None = None
    foe_balls: int | None = None
    if read_balls and eff_scene == "command_phase":
        mine_balls, foe_balls = read_pokeballs_alive(frame, fmt)

    pp_slot: str | None = None
    pp_vals: list[tuple[int, int] | None] = []
    pp_by_slot: dict[str, list[tuple[int, int] | None]] = {}
    if read_pp and eff_scene == "command_phase":
        pp_slot, pp_vals = read_move_menu_pp(frame, fmt)
        if pp_slot and pp_vals:
            pp_by_slot[pp_slot] = pp_vals

    return HudSnapshot(
        timestamp=timestamp,
        scene=eff_scene,
        slots=slots,
        top_banner=top,
        top_banner_turns=top_turns,
        top_banners=top_banners,
        mine_balls_alive=mine_balls,
        foe_balls_alive=foe_balls,
        move_pp_slot=pp_slot,
        move_pp=pp_vals,
        move_pp_by_slot=pp_by_slot,
    )
