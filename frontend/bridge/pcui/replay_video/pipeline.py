"""End-to-end reusable ingestion pipeline for standard 16:9 Pokémon Champions battle recordings.

Entry point: `ingest_battle_video(video_path, mine_team, ...)` -> `IngestResult`.

Sampling strategy (fast & accurate):
  1. Single streaming ffmpeg pass at `fps` (default 2.0 fps, 1280x720 BGR).
  2. Pure-CV scene classification (~0.3 ms/frame) spots `team_preview`, `command_phase`, and
     `action_phase` without touching OCR on idle frames.
  3. On `team_preview` (once stable), extracts format, player nickname map, and opponent 6-preview.
  4. On `command_phase` entry (once settled after ~1.0 s), reads the full crisp HUD + top field
     banner to anchor exact turn boundaries and verify every slot's HP.
  5. During `action_phase`:
       - Change-gated white-outlined caption OCR reads every battle line (~20 ms/line).
       - Monitors each slot card's pop-out HP region via tiny pixel-diff thumbnails and reads the
         settled pop-out HP once stable for >= 2 frames (~0.5–1.0 s), capturing mid-turn hits,
         Focus Sash, Life Orb recoil, and berry heals before the next move fires!
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np

from . import layout
from .dex_lookup import VideoDex
from .hud_matcher import detect_active_mine_move_slot, read_move_menu_pp
from .hud_reader import (
    classify_scene,
    is_slot_card_present,
    read_hud_snapshot,
    read_slot_card,
    read_top_field_banner_entry,
)
from .item_matcher import item_template_bank_available, match_popup_item_sprite
from .ocr_backend import OcrBackend, segment_white_text_lines, segment_white_text_lines_with_boxes
from .preview_matcher import match_popup_pokemon_sprite, template_bank_available
from .preview_reader import read_preview_screen
from .turn_assembler import RawTimelineRecord, TurnAssembler
from .types import FormatId, HudSlotReading, HudSnapshot, IngestDiagnostics, IngestResult, PreviewInfo
from .video_source import iter_frames, probe_video


def _compute_known_max_hps(mine_team: list[dict[str, Any]], dex: VideoDex) -> set[int]:
    out: set[int] = set()
    for m in mine_team:
        sp = dex.resolve_pokemon(str(m.get("species", "")))
        if sp:
            hp_sp = int((m.get("spread") or {}).get("hp", 0))
            mhp = dex.max_hp_of(sp, hp_sp)
            if mhp:
                out.add(mhp)
    return out


def _roi_thumb(img: np.ndarray, size: tuple[int, int] = (48, 16)) -> np.ndarray:
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    return cv2.resize(gray, size, interpolation=cv2.INTER_AREA).astype(np.float32)


def _hud_quality_score(hud: HudSnapshot, fmt: FormatId) -> tuple[int, int]:
    """Return `(score, max_possible_score)` for command-phase HUD completeness."""
    mine_ok = 0
    foe_ok = 0
    score = 0
    expected_per_side = 2 if fmt == "double" else 1
    for sl_name, sr in hud.slots.items():
        if not sr.present:
            continue
        hp_d = sr.to_hp_dict()
        valid_hp = False
        if sr.side == "mine":
            valid_hp = hp_d is not None and hp_d.get("current") is not None and hp_d.get("max") is not None
            if valid_hp:
                mine_ok += 1
        else:
            valid_hp = hp_d is not None and hp_d.get("percent") is not None
            if valid_hp:
                foe_ok += 1
        if valid_hp:
            score += 2
        if sr.canonical_species or sr.raw_name:
            score += 1
    if mine_ok == 0 or foe_ok == 0:
        return 0, expected_per_side * 6
    return score, expected_per_side * 6


def _fast_msg_has_bright_text(msg_roi: np.ndarray) -> bool:
    """Stride-2 pre-filter (~0.04 ms) skipping dark/empty action frames before caption segmentation."""
    sub = msg_roi[::2, ::2]
    hsv = cv2.cvtColor(sub, cv2.COLOR_BGR2HSV)
    white = (hsv[:, :, 2] >= 200) & (hsv[:, :, 1] <= 58)
    yellow = (hsv[:, :, 2] >= 215) & (hsv[:, :, 0] >= 20) & (hsv[:, :, 0] <= 36) & (hsv[:, :, 1] >= 130)
    cnt = int((white | yellow).sum())
    return 18 <= cnt <= int(sub.shape[0] * sub.shape[1] * 0.35)


def _fast_popup_ribbon_present(roi_bgr: np.ndarray, side: str) -> bool:
    """Stride-2 pre-filter (~0.04 ms) rejecting obvious non-popup frames before full segmentation."""
    sub = roi_bgr[::2, ::2]
    hsv = cv2.cvtColor(sub, cv2.COLOR_BGR2HSV)
    h_c, s_c, v_c = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]
    white = (v_c >= 200) & (s_c <= 58)
    w_ratio = float(white.mean())
    if not (0.008 <= w_ratio <= 0.28):
        return False
    bg = hsv[~white]
    if bg.size == 0 or float(bg[:, 2].mean()) > 178.0:
        return False
    navy = (bg[:, 0] >= 96) & (bg[:, 0] <= 152) & (bg[:, 1] >= 40) & (bg[:, 2] >= 25)
    if side == "mine":
        return float(navy.mean()) >= 0.22
    crimson = ((bg[:, 0] >= 142) | (bg[:, 0] <= 14)) & (bg[:, 1] >= 45) & (bg[:, 2] >= 35)
    return float((navy | crimson).mean()) >= 0.22


def _is_plausible_popup(
    roi_bgr: np.ndarray,
    crops: list[np.ndarray],
    white_mask: np.ndarray,
    side: str = "mine",
    boxes: list[tuple[int, int, int, int]] | None = None,
) -> bool:
    """Fast pure-CV gate for 2-line left/right ability/item popups (blocks solid white sprites/flashes)."""
    if len(crops) != 2:
        return False
    h, w = roi_bgr.shape[:2]
    for c in crops:
        ch, cw = c.shape[:2]
        if not (10 <= ch <= 42 and 20 <= cw <= max(260, int(w * 0.96))):
            return False
    # Official Champions popups have two tight stacked lines: flush-left on mine side, flush-right on foe side
    if boxes is not None and len(boxes) == 2:
        (y0_a, y1_a, x0_a, x1_a), (y0_b, y1_b, x0_b, x1_b) = boxes
        v_gap = y0_b - y1_a
        if not (-2 <= v_gap <= 22):
            return False
        if side == "mine":
            if x0_a > int(w * 0.25) or x0_b > int(w * 0.25):
                return False
        else:
            if x1_a < int(w * 0.65) or x1_b < int(w * 0.65):
                return False
    # Reject solid white blobs (e.g. Maushold sprite or full-screen attack flash)
    white_ratio = float(white_mask.mean())
    if not (0.01 <= white_ratio <= 0.25):
        return False
    hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
    bg = hsv[white_mask == 0]
    if bg.size == 0:
        return False
    bg_v = float(bg[:, 2].mean())
    if bg_v > 175.0:
        return False
    # Official Champions ability/item popups sit on a solid dark-navy/indigo ribbon plate
    # (with a thin indigo or crimson accent edge on mine/foe sides).
    navy_plate = (bg[:, 0] >= 96) & (bg[:, 0] <= 152) & (bg[:, 1] >= 40) & (bg[:, 2] >= 25)
    if side == "mine":
        ribbon = float(navy_plate.mean())
    else:
        crimson = ((bg[:, 0] >= 142) | (bg[:, 0] <= 14)) & (bg[:, 1] >= 45) & (bg[:, 2] >= 35)
        ribbon = float((navy_plate | crimson).mean())
    if ribbon < 0.25:
        return False
    return True


def ingest_battle_video(
    video_path: str | Path,
    mine_team: list[dict[str, Any]],
    *,
    fmt: FormatId | None = None,
    start_sec: float = 0.0,
    end_sec: float | None = None,
    fps: float = 2.0,
    foe_preview_override: list[str] | None = None,
    foe_recognizer: Callable[[np.ndarray, VideoDex], tuple[list[str], list[str]]] | None = None,
    enable_vlm_preview: bool = False,
    dex: VideoDex | None = None,
    ocr: OcrBackend | None = None,
) -> IngestResult:
    """Ingest one standard 16:9 official game recording into `quark_drive_replay_snapshot.v1`."""
    t_wall0 = time.monotonic()
    meta = probe_video(video_path)
    dex = dex or VideoDex()
    ocr = ocr or OcrBackend()
    known_max_hps = _compute_known_max_hps(mine_team, dex)
    mine_roster: list[str] = [
        dex.resolve_pokemon(str(m.get("species", ""))) or str(m.get("species", ""))
        for m in mine_team
        if m.get("species")
    ]
    mine_item_to_owners: dict[str, list[str]] = {}
    mine_items: list[str] = []
    for sp, m in zip(mine_roster, mine_team):
        it_raw = m.get("item")
        if it_raw:
            it_c = dex.resolve_item(str(it_raw))
            if it_c:
                mine_items.append(it_c)
                mine_item_to_owners.setdefault(it_c, []).append(sp)
    foe_roster_live: list[str] = list(dict.fromkeys(foe_preview_override or []))
    has_sprite_bank = template_bank_available()
    has_item_bank = item_template_bank_available()

    preview: PreviewInfo | None = None
    active_fmt: FormatId | None = fmt
    records: list[RawTimelineRecord] = []

    frames_decoded = 0
    battle_started = False
    cmd_consecutive = 0
    cmd_entered_at: float = -999.0
    cmd_emitted = False
    cmd_best_hud: HudSnapshot | None = None
    cmd_best_score: int = 0
    cmd_record_idx: int | None = None
    cmd_first_frame: np.ndarray | None = None
    preview_frames_seen = 0
    preview_samples: list[np.ndarray] = []
    preview_sample_ts: list[float] = []
    preview_primary_frame: np.ndarray | None = None
    preview_primary_ts: float = 0.0

    def _finalize_preview() -> None:
        nonlocal preview, active_fmt
        if preview is not None or preview_primary_frame is None:
            return
        preview = read_preview_screen(
            preview_primary_frame,
            timestamp=preview_primary_ts,
            mine_team=mine_team,
            ocr=ocr,
            dex=dex,
            default_format=fmt,
            foe_frames=preview_samples if preview_samples else None,
            foe_preview_override=foe_preview_override,
            foe_recognizer=foe_recognizer,
            enable_vlm=enable_vlm_preview,
        )
        active_fmt = fmt or preview.format
        if preview.foe_preview:
            foe_roster_live[:] = list(dict.fromkeys(preview.foe_preview))
        preview_samples.clear()

    prev_msg_thumb: np.ndarray | None = None
    prev_msg_mask_bin: np.ndarray | None = None
    prev_msg_lines: int = 0
    last_msg_text: str = ""
    battle_end_at: float | None = None
    popup_keys = ("mine_top", "mine_bot", "foe_top", "foe_bot")
    prev_popup_thumb: dict[str, np.ndarray | None] = {k: None for k in popup_keys}
    prev_popup_mask_bin: dict[str, np.ndarray | None] = {k: None for k in popup_keys}
    prev_popup_rej_icon: dict[str, np.ndarray | None] = {k: None for k in popup_keys}
    last_popup_sig: dict[str, str] = {k: "" for k in popup_keys}

    # Per-slot name-plate, sprite & top-banner caches (avoids re-reading unchanged static HUD elements)
    slot_name_cache: dict[str, tuple[np.ndarray, str]] = {}
    slot_sprite_cache: dict[str, tuple[np.ndarray, str | None, str | None, float]] = {}
    banner_cache: dict[str, Any] = {}

    # Per-slot pop-out HP stability tracker during action phase
    slot_present_prev: dict[str, bool] = {}
    slot_hp_thumb_prev: dict[str, np.ndarray | None] = {}
    slot_stable_ticks: dict[str, int] = {}
    slot_last_emitted_hp: dict[str, tuple[Any, ...]] = {}

    def _sync_slot_hp_cache(hud: HudSnapshot) -> None:
        for sl_name, sr in hud.slots.items():
            hp_d = sr.to_hp_dict()
            if hp_d:
                slot_last_emitted_hp[sl_name] = (hp_d.get("kind"), hp_d.get("current"), hp_d.get("percent"))

    def _reset_popup_cache() -> None:
        for k in popup_keys:
            prev_popup_thumb[k] = None
            prev_popup_mask_bin[k] = None
            prev_popup_rej_icon[k] = None
            last_popup_sig[k] = ""

    def _merge_command_extras(hud: HudSnapshot, frame_i: np.ndarray) -> None:
        """Collect rotated top field banners & 4-move submenu PP across sustained command frames."""
        assert active_fmt is not None
        # 1. Sample rotated top field banner every 2nd command frame (~1 Hz, ~0.3 ms when cached/empty)
        if cmd_consecutive % 2 == 0:
            tb_txt, tb_turns = read_top_field_banner_entry(frame_i, ocr=ocr, banner_cache=banner_cache)
            if tb_txt:
                if not hud.top_banner:
                    hud.top_banner = tb_txt
                    hud.top_banner_turns = tb_turns
                existing = {b[0]: idx for idx, b in enumerate(hud.top_banners)}
                if tb_txt not in existing:
                    hud.top_banners.append((tb_txt, tb_turns))
                elif tb_turns is not None and hud.top_banners[existing[tb_txt]][1] is None:
                    hud.top_banners[existing[tb_txt]] = (tb_txt, tb_turns)
        # 2. Sample 4-move submenu PP (zero OCR, ~1.2 ms) ONLY when the currently active slot hasn't been read yet!
        expected_mine_slots = [sl for sl, sr in hud.slots.items() if sr.side == "mine" and sr.present]
        if any(sl not in hud.move_pp_by_slot for sl in expected_mine_slots):
            cur_active = detect_active_mine_move_slot(frame_i, active_fmt)
            if cur_active and cur_active not in hud.move_pp_by_slot:
                pp_slot, pp_vals = read_move_menu_pp(frame_i, active_fmt)
                if pp_slot and pp_vals:
                    hud.move_pp_by_slot[pp_slot] = pp_vals
                    if hud.move_pp_slot is None:
                        hud.move_pp_slot = pp_slot
                        hud.move_pp = pp_vals

    def _flush_pending_command() -> None:
        nonlocal cmd_consecutive, cmd_emitted, cmd_best_hud, cmd_best_score, cmd_record_idx, cmd_first_frame
        if cmd_consecutive <= 0:
            return
        if not cmd_emitted and cmd_consecutive == 1 and cmd_first_frame is not None and active_fmt is not None:
            hud1 = read_hud_snapshot(
                cmd_first_frame,
                timestamp=cmd_entered_at,
                fmt=active_fmt,
                ocr=ocr,
                known_max_hps=known_max_hps,
                read_top_banner=True,
                mine_roster=mine_roster,
                foe_roster=foe_roster_live or None,
                name_cache=slot_name_cache,
                sprite_cache=slot_sprite_cache,
                banner_cache=banner_cache,
                scene="command_phase",
            )
            sc1, _ = _hud_quality_score(hud1, active_fmt)
            if sc1 > 0:
                cmd_best_hud = hud1
                cmd_best_score = sc1
        if not cmd_emitted and cmd_best_hud is not None and cmd_best_score > 0:
            records.append(RawTimelineRecord(timestamp=cmd_entered_at, kind="cmd_enter", hud=cmd_best_hud))
            _sync_slot_hp_cache(cmd_best_hud)
        cmd_consecutive = 0
        cmd_emitted = False
        cmd_best_hud = None
        cmd_best_score = 0
        cmd_record_idx = None
        cmd_first_frame = None

    for t, frame in iter_frames(video_path, fps=fps, start_sec=start_sec, end_sec=end_sec):
        if battle_end_at is not None and t >= battle_end_at + 3.0:
            break
        frames_decoded += 1
        scene = classify_scene(frame, allow_team_preview=not battle_started)

        # 1. Team preview screen: collect up to 3 spaced frames (>= 1.5 s apart) so temporal median
        #    clears animated arena background streaks before running deterministic opponent recognition.
        if scene == "team_preview":
            preview_frames_seen += 1
            if preview is None and preview_frames_seen >= 2:
                if preview_primary_frame is None:
                    preview_primary_frame = frame
                    preview_primary_ts = t
                if len(preview_samples) < 3 and (not preview_sample_ts or (t - preview_sample_ts[-1]) >= 1.5):
                    preview_samples.append(frame)
                    preview_sample_ts.append(t)
                if len(preview_samples) >= 3:
                    _finalize_preview()
            cmd_consecutive = 0
            cmd_emitted = False
            cmd_best_hud = None
            cmd_best_score = 0
            cmd_record_idx = None
            cmd_first_frame = None
            prev_msg_thumb = None
            prev_msg_lines = 0
            _reset_popup_cache()
            continue

        if preview is None and preview_primary_frame is not None:
            _finalize_preview()

        # 1b. In-battle switch / team status overlay: commit any pending top-level command wheel entry
        #     so immediate-switch turns stay cleanly bounded, and skip overlay caption/popup OCR.
        if scene == "battle_overlay":
            _flush_pending_command()
            prev_msg_thumb = None
            prev_msg_lines = 0
            _reset_popup_cache()
            continue

        # Fallback format if clip started mid-battle without team preview
        if active_fmt is None:
            has_double_slots = (
                is_slot_card_present(frame, layout.MINE_SLOTS["mine_b"], "mine")
                or is_slot_card_present(frame, layout.foe_slots_for("double")["foe_a"], "foe")
            )
            active_fmt = "double" if has_double_slots else "single"

        # 2. Command phase (HUD-verified turn boundary; covers both 战斗/宝可梦 wheel and 4-move submenu!)
        if scene == "command_phase":
            battle_started = True
            if cmd_consecutive == 0:
                cmd_entered_at = t
                cmd_emitted = False
                cmd_best_hud = None
                cmd_best_score = 0
                cmd_record_idx = None
                cmd_first_frame = frame
            cmd_consecutive += 1

            # Wait until >= 2 consecutive frames when available so HUD slide-in finishes cleanly
            if cmd_consecutive >= 2:
                expected_max = (2 if active_fmt == "double" else 1) * 6
                if cmd_best_score < expected_max:
                    hud = read_hud_snapshot(
                        frame,
                        timestamp=t,
                        fmt=active_fmt,
                        ocr=ocr,
                        known_max_hps=known_max_hps,
                        read_top_banner=True,
                        mine_roster=mine_roster,
                        foe_roster=foe_roster_live or None,
                        name_cache=slot_name_cache,
                        sprite_cache=slot_sprite_cache,
                        banner_cache=banner_cache,
                        scene="command_phase",
                    )
                    score, _ = _hud_quality_score(hud, active_fmt)
                    if score > cmd_best_score:
                        if cmd_best_hud is not None:
                            # Preserve any already-collected rotated banners & PP readings
                            for b_entry in cmd_best_hud.top_banners:
                                if b_entry[0] not in {x[0] for x in hud.top_banners}:
                                    hud.top_banners.append(b_entry)
                            for pp_sl, pp_v in cmd_best_hud.move_pp_by_slot.items():
                                hud.move_pp_by_slot.setdefault(pp_sl, pp_v)
                        cmd_best_score = score
                        cmd_best_hud = hud
                        if cmd_emitted and cmd_record_idx is not None:
                            records[cmd_record_idx].hud = hud
                            _sync_slot_hp_cache(hud)
                elif cmd_best_hud is not None:
                    _merge_command_extras(cmd_best_hud, frame)
                if not cmd_emitted and cmd_best_hud is not None and cmd_best_score > 0:
                    if cmd_best_score >= expected_max or cmd_consecutive >= 3:
                        cmd_record_idx = len(records)
                        records.append(RawTimelineRecord(timestamp=cmd_entered_at, kind="cmd_enter", hud=cmd_best_hud))
                        cmd_emitted = True
                        _sync_slot_hp_cache(cmd_best_hud)
            prev_msg_thumb = None
            prev_msg_lines = 0
            _reset_popup_cache()
            continue

        # 3. Action phase: battle captions + ability/item popups + pop-out HP cards
        if cmd_consecutive > 0:
            _flush_pending_command()

        # 3a. Geometry-filtered, dark-outline-gated & stroke-IoU-deduplicated battle caption OCR:
        msg_roi = layout.BATTLE_MESSAGE_BOX.slice_frame(frame)
        crops: list[np.ndarray] = []
        filt_boxes: list[tuple[int, int, int, int]] = []
        raw_white_mask: np.ndarray | None = None
        if _fast_msg_has_bright_text(msg_roi):
            raw_crops, raw_white_mask, raw_boxes = segment_white_text_lines_with_boxes(
                msg_roi, min_row_pixels=4, min_line_height=8, suppress_bg=True
            )
            h_m, w_m = msg_roi.shape[:2]
            for crop_i, (by0, by1, bx0, bx1) in zip(raw_crops, raw_boxes):
                bh = by1 - by0
                byc = 0.5 * (by0 + by1)
                if (
                    0.13 * h_m <= bh <= 0.38 * h_m
                    and 0.15 * h_m <= byc <= 0.80 * h_m
                    and bx0 <= 0.08 * w_m
                ):
                    crops.append(crop_i)
                    filt_boxes.append((by0, by1, bx0, bx1))
            if len(crops) > 2:
                crops = crops[:2]
                filt_boxes = filt_boxes[:2]
        if crops and raw_white_mask is not None:
            white_mask = np.zeros_like(raw_white_mask)
            for by0, by1, bx0, bx1 in filt_boxes:
                white_mask[by0:by1, bx0:bx1 + 1] = raw_white_mask[by0:by1, bx0:bx1 + 1]
            white_frac = float(white_mask.mean())
            ring = cv2.dilate(white_mask, np.ones((5, 5), np.uint8), iterations=1) & (1 - white_mask)
            ring_px = int(ring.sum())
            dark_ring = 0.0
            if ring_px > 0 and white_frac <= 0.30:
                msg_v = cv2.cvtColor(msg_roi, cv2.COLOR_BGR2HSV)[:, :, 2]
                dark_ring = float((msg_v[ring > 0] <= 115).mean())
            thumb = cv2.resize(white_mask * 255, (96, 18), interpolation=cv2.INTER_AREA).astype(np.float32)
            mask_bin = thumb > 20.0
            diff = 999.0 if prev_msg_thumb is None else float(np.abs(thumb - prev_msg_thumb).mean())
            if prev_msg_mask_bin is not None and len(crops) == prev_msg_lines:
                inter = int(np.logical_and(mask_bin, prev_msg_mask_bin).sum())
                union = int(np.logical_or(mask_bin, prev_msg_mask_bin).sum())
                stroke_iou = (inter / union) if union > 0 else 1.0
            else:
                stroke_iou = 0.0
            if dark_ring >= 0.08:
                if (len(crops) != prev_msg_lines) or (diff > 1.8 and stroke_iou < 0.85) or diff >= 8.0:
                    prev_msg_thumb = thumb
                    prev_msg_mask_bin = mask_bin
                    prev_msg_lines = len(crops)
                    rows = ocr.rec_lines(crops, lang="ch", min_conf=0.46)
                    txt = " ".join(s for s, _ in rows).strip()
                    if txt and txt != last_msg_text:
                        records.append(RawTimelineRecord(timestamp=t, kind="caption", text=txt))
                        last_msg_text = txt
                        if preview is not None and (t - preview.timestamp) >= 8.0 and any("\u4e00" <= ch <= "\u9fff" for ch in txt):
                            battle_started = True
                        if battle_started and battle_end_at is None and any(
                            kw in txt for kw in ("战胜了", "赢得了胜利", "打败了", "输掉了", "眼前一黑", "选择了投降")
                        ):
                            battle_end_at = t
        else:
            prev_msg_thumb = None
            prev_msg_mask_bin = None
            prev_msg_lines = 0
            last_msg_text = ""

        # 3b. Left / right ability & item notification popups — gated by outer Menu/Bag sprite icons!
        #     Real Champions popups ALWAYS render either the triggering Pokémon's Menu Sprite (ability)
        #     or the triggered item's Bag Sprite (held item) in `POPUP_ICON_BOXES[p_key]`. Visual icon
        #     matching eliminates >95% of false-positive arena/VFX popup OCR, identifies held items
        #     language-independently, and locks ability owners even under foreign/custom nicknames.
        popup_specs = (
            ("mine_top", "mine", layout.POPUP_LEFT_TOP, True),
            ("mine_bot", "mine", layout.POPUP_LEFT_BOT, False),
            ("foe_top", "foe", layout.POPUP_RIGHT_TOP, True),
            ("foe_bot", "foe", layout.POPUP_RIGHT_BOT, False),
        )
        for p_key, p_side, p_rect, is_top_slot in popup_specs:
            p_roi = p_rect.slice_frame(frame)
            if not _fast_popup_ribbon_present(p_roi, p_side):
                prev_popup_thumb[p_key] = None
                prev_popup_mask_bin[p_key] = None
                prev_popup_rej_icon[p_key] = None
                last_popup_sig[p_key] = ""
                continue
            p_crops, p_white, p_boxes = segment_white_text_lines_with_boxes(
                p_roi, min_row_pixels=4, min_line_height=8, max_line_height=34, suppress_bg=True
            )
            if not _is_plausible_popup(p_roi, p_crops, p_white, side=p_side, boxes=p_boxes):
                prev_popup_thumb[p_key] = None
                prev_popup_mask_bin[p_key] = None
                prev_popup_rej_icon[p_key] = None
                last_popup_sig[p_key] = ""
                continue
            p_thumb = cv2.resize(p_white * 255, (64, 18), interpolation=cv2.INTER_AREA).astype(np.float32)
            p_mask_bin = p_thumb > 20.0
            prev_pt = prev_popup_thumb[p_key]
            prev_pm = prev_popup_mask_bin[p_key]
            p_diff = 999.0 if prev_pt is None else float(np.abs(p_thumb - prev_pt).mean())
            if prev_pm is not None:
                p_inter = int(np.logical_and(p_mask_bin, prev_pm).sum())
                p_union = int(np.logical_or(p_mask_bin, prev_pm).sum())
                p_iou = (p_inter / p_union) if p_union > 0 else 1.0
            else:
                p_iou = 0.0
            if not ((p_diff > 2.5 and p_iou < 0.85) or p_diff >= 8.0):
                continue

            side_roster = mine_roster if p_side == "mine" else foe_roster_live
            icon_rect = layout.POPUP_ICON_BOXES[p_key]
            icon_sp: str | None = None
            icon_it: str | None = None

            if has_sprite_bank and has_item_bank and len(side_roster) >= 1:
                # Skip re-running icon matchers if the outer icon region is unchanged since a rejected frame
                icon_th = _roi_thumb(icon_rect.slice_frame(frame), (16, 16))
                prev_rej = prev_popup_rej_icon[p_key]
                if prev_rej is not None and float(np.abs(icon_th - prev_rej).mean()) < 3.5:
                    continue
                if is_top_slot:
                    # Upper slot is primarily held items; check Bag sprite first, then Menu sprite for stacked abilities
                    im = match_popup_item_sprite(
                        frame,
                        p_key,
                        candidate_items=mine_items if p_side == "mine" else None,
                    )
                    if im.item:
                        icon_it = im.item
                    else:
                        pm = match_popup_pokemon_sprite(frame, icon_rect, side_roster)
                        if pm.base_species:
                            icon_sp = pm.base_species
                else:
                    # Lower slot is primarily abilities; check Menu sprite first, then Bag sprite
                    pm = match_popup_pokemon_sprite(frame, icon_rect, side_roster)
                    if pm.base_species:
                        icon_sp = pm.base_species
                    else:
                        im = match_popup_item_sprite(
                            frame,
                            p_key,
                            candidate_items=mine_items if p_side == "mine" else None,
                        )
                        if im.item:
                            icon_it = im.item

                # Strict visual icon gate when full roster is known: if NEITHER a Pokémon sprite NOR an item icon
                # appears beside the popup ribbon, this is an arena/VFX false positive — skip OCR completely!
                # Cache the rejected icon thumbnail so static arena backgrounds cost 0.01 ms while sliding popups still trigger.
                if icon_sp is None and icon_it is None and len(side_roster) >= 3:
                    prev_popup_rej_icon[p_key] = icon_th
                    continue
                prev_popup_rej_icon[p_key] = None

            prev_popup_thumb[p_key] = p_thumb
            prev_popup_mask_bin[p_key] = p_mask_bin

            if icon_it is not None:
                # Item already deterministically identified from official Bag sprite!
                if p_side == "mine" and len(mine_item_to_owners.get(icon_it, [])) == 1:
                    # Unique owner on our team (Item Clause) -> ZERO OCR!
                    owner_sp = mine_item_to_owners[icon_it][0]
                    sig = f"item:{owner_sp}:{icon_it}"
                    if sig != last_popup_sig[p_key]:
                        last_popup_sig[p_key] = sig
                        records.append(
                            RawTimelineRecord(
                                timestamp=t,
                                kind="popup",
                                text=f"{dex.base_zh_label(owner_sp)}的\n{icon_it}",
                                side_hint=p_side,  # type: ignore[arg-type]
                                icon_species=owner_sp,
                                icon_item=icon_it,
                            )
                        )
                else:
                    # Read ONLY Line 1 (owner name) — saves 50% OCR and stays language-independent on the item!
                    l1_rows = ocr.rec_lines([p_crops[0]], lang="ch", min_conf=0.45)
                    l1_txt = l1_rows[0][0] if l1_rows else ""
                    sig = f"item:{l1_txt}:{icon_it}"
                    if sig != last_popup_sig[p_key]:
                        last_popup_sig[p_key] = sig
                        records.append(
                            RawTimelineRecord(
                                timestamp=t,
                                kind="popup",
                                text=f"{l1_txt}\n{icon_it}",
                                side_hint=p_side,  # type: ignore[arg-type]
                                icon_item=icon_it,
                            )
                        )
            elif icon_sp is not None:
                # Ability owner already deterministically locked from outer Menu Sprite -> read ONLY Line 2!
                l2_rows = ocr.rec_lines([p_crops[1]], lang="ch", min_conf=0.48)
                if l2_rows:
                    l2_txt = l2_rows[0][0]
                    sig = f"ab:{icon_sp}:{l2_txt}"
                    if sig != last_popup_sig[p_key]:
                        last_popup_sig[p_key] = sig
                        records.append(
                            RawTimelineRecord(
                                timestamp=t,
                                kind="popup",
                                text=f"{dex.base_zh_label(icon_sp)}的\n{l2_txt}",
                                side_hint=p_side,  # type: ignore[arg-type]
                                icon_species=icon_sp,
                            )
                        )
            else:
                # Legacy 2-line OCR fallback (only reached if no preview screen / missing template banks)
                p_rows = ocr.rec_lines(p_crops, lang="ch", min_conf=0.48)
                if len(p_rows) == 2:
                    p_txt = f"{p_rows[0][0]}\n{p_rows[1][0]}"
                    if p_txt != last_popup_sig[p_key]:
                        last_popup_sig[p_key] = p_txt
                        records.append(RawTimelineRecord(timestamp=t, kind="popup", text=p_txt, side_hint=p_side))  # type: ignore[arg-type]

        # 3c. Action-phase pop-out HP cards (read once the HP digits stop animating and stabilize)
        for sl_name, card_layout in layout.all_slots_for(active_fmt).items():
            side = "mine" if sl_name.startswith("mine_") else "foe"
            present = is_slot_card_present(frame, card_layout, side)
            if not present:
                slot_present_prev[sl_name] = False
                slot_hp_thumb_prev[sl_name] = None
                slot_stable_ticks[sl_name] = 0
                continue
            hp_thumb = _roi_thumb(card_layout.hp_text.slice_frame(frame), (40, 14))
            prev_th = slot_hp_thumb_prev.get(sl_name)
            if prev_th is not None and float(np.abs(hp_thumb - prev_th).mean()) < 4.5:
                slot_stable_ticks[sl_name] = slot_stable_ticks.get(sl_name, 0) + 1
            else:
                slot_stable_ticks[sl_name] = 0
            slot_hp_thumb_prev[sl_name] = hp_thumb
            slot_present_prev[sl_name] = True

            # Trigger read when HP text has settled for 1 consecutive step (0.5 s at 2 fps)
            if slot_stable_ticks[sl_name] == 1:
                sr: HudSlotReading = read_slot_card(
                    frame,
                    slot=sl_name,
                    side=side,
                    card_layout=card_layout,
                    ocr=ocr,
                    known_max_hps=known_max_hps,
                    read_name=True,
                    roster_species=mine_roster if side == "mine" else (foe_roster_live or None),
                    name_cache=slot_name_cache,
                    sprite_cache=slot_sprite_cache,
                )
                hp_d = sr.to_hp_dict()
                # Reject false-positive action-phase foe cards triggered by bright red VFX (e.g. Drought sun flash):
                # real foe cards have a sprite-locked species OR readable name OR dark lower HP plate.
                has_identity = bool(
                    sr.canonical_species
                    or (sr.raw_name and any(ch.isalnum() or ("\u4e00" <= ch <= "\u9fff") for ch in sr.raw_name))
                )
                has_dark_hp_plate = False
                if side == "foe" and not has_identity and hp_d is not None and hp_d.get("percent") is not None:
                    hp_plate_hsv = cv2.cvtColor(card_layout.hp_text.slice_frame(frame), cv2.COLOR_BGR2HSV)
                    has_dark_hp_plate = float(hp_plate_hsv[:, :, 2].mean()) < 135.0
                if hp_d is not None and sr.confidence >= 0.8 and (side == "mine" or has_identity or has_dark_hp_plate):
                    hp_sig = (hp_d.get("kind"), hp_d.get("current"), hp_d.get("percent"), sr.sprite_form)
                    if slot_last_emitted_hp.get(sl_name) != hp_sig:
                        slot_last_emitted_hp[sl_name] = hp_sig
                        records.append(RawTimelineRecord(timestamp=t, kind="hud_popup", slot_reading=sr))

    if preview is None and preview_primary_frame is not None:
        _finalize_preview()

    final_fmt: FormatId = active_fmt or fmt or "double"
    if preview is None:
        preview = PreviewInfo(
            format=final_fmt,
            timestamp=start_sec,
            foe_preview=list(foe_preview_override or []),
            foe_preview_source="caller_override" if foe_preview_override else "no_preview_screen",
        )

    assembler = TurnAssembler(fmt=final_fmt, mine_team=mine_team, preview=preview, dex=dex)
    snapshot = assembler.assemble(records)

    diag = IngestDiagnostics(
        video_path=str(Path(video_path)),
        duration_sec=(end_sec - start_sec) if end_sec is not None else meta.duration_sec,
        format=final_fmt,
        frames_decoded=frames_decoded,
        ocr_calls=ocr.call_count,
        elapsed_sec=time.monotonic() - t_wall0,
        preview={
            "timestamp": round(preview.timestamp, 2),
            "format": preview.format,
            "mineNicknames": preview.mine_nicknames,
            "foePreview": assembler.foe_roster[:6],
            "foePreviewSource": preview.foe_preview_source,
        },
        unparsed_messages=assembler.unparsed_messages,
        warnings=assembler.warnings,
        turn_timestamps=assembler.turn_timestamps,
    )
    return IngestResult(snapshot=snapshot, winner=assembler.winner, diagnostics=diag)
