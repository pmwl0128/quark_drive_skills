"""Zero-OCR deterministic HUD HP digit & status-badge matchers for Pokémon Champions 16:9 UI.

Loads precompiled numeric templates from `data/hud_templates.npz` (`allow_pickle=False`, ~23 KB):
  1. 10 large italic HP digits (`0..9`) + 12 small italic HP glyphs (`0..9`, `/`, `%`) with
     isolated foreground+outline masks. Recognizes both player exact HP (`cur/mx`) and opponent
     percentage HP (`pct%`) in ~1–2 ms via masked zero-mean NCC, completely language-independent
     (works identically on Chinese / English / Japanese recordings).
  2. Top-shoulder circular status-badge detector (`Burned`, `Paralyzed`, `Asleep`, `Frozen`,
     `Poisoned`) via circular ring NCC + dark-navy interior verification + calibrated Lab color
     & 24x24 glyph silhouette scoring (~0.15 ms/slot).
"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from . import layout

_DEFAULT_NPZ = Path(__file__).resolve().parent / "data" / "hud_templates.npz"


@dataclass(frozen=True)
class HudTemplateBank:
    large_digits: dict[str, tuple[np.ndarray, np.ndarray]]
    small_digits: dict[str, tuple[np.ndarray, np.ndarray]]
    slash_tmpl: tuple[np.ndarray, np.ndarray]
    pct_tmpl: tuple[np.ndarray, np.ndarray]
    mine_wh: tuple[int, int]
    foe_wh: tuple[int, int]
    badge_wh: tuple[int, int]
    status_ring_tmpl: np.ndarray
    status_ring_mask: np.ndarray
    status_classes: tuple[str, ...]
    status_lab_centers: np.ndarray
    status_max_lab_dists: np.ndarray
    status_hue_bounds: np.ndarray
    status_glyphs_24: np.ndarray
    meta: dict[str, Any]


_BANK_LOCK = threading.Lock()
_BANK_CACHE: dict[Path, HudTemplateBank] = {}


def load_hud_template_bank(path: Path | None = None) -> HudTemplateBank | None:
    target = (path or _DEFAULT_NPZ).resolve()
    with _BANK_LOCK:
        cached = _BANK_CACHE.get(target)
        if cached is not None:
            return cached
        if not target.is_file():
            return None
        with np.load(target, allow_pickle=False) as z:
            meta = json.loads(str(z["meta_json"][0]))
            large_digits = {
                str(d): (z[f"large_p_{d}"].astype(np.float32), z[f"large_m_{d}"].astype(np.uint8))
                for d in range(10)
            }
            small_digits = {
                str(d): (z[f"small_p_{d}"].astype(np.float32), z[f"small_m_{d}"].astype(np.uint8))
                for d in range(10)
            }
            slash_tmpl = (z["small_p_slash"].astype(np.float32), z["small_m_slash"].astype(np.uint8))
            pct_tmpl = (z["small_p_pct"].astype(np.float32), z["small_m_pct"].astype(np.uint8))
            mine_w, mine_h = meta["hp_text_canonical_sizes"]["mine"]
            foe_w, foe_h = meta["hp_text_canonical_sizes"]["foe"]
            badge_w, badge_h = meta["status_badge"]["canonical_roi_size"]
            bank = HudTemplateBank(
                large_digits=large_digits,
                small_digits=small_digits,
                slash_tmpl=slash_tmpl,
                pct_tmpl=pct_tmpl,
                mine_wh=(int(mine_w), int(mine_h)),
                foe_wh=(int(foe_w), int(foe_h)),
                badge_wh=(int(badge_w), int(badge_h)),
                status_ring_tmpl=z["status_ring_tmpl"].astype(np.float32),
                status_ring_mask=z["status_ring_mask"].astype(np.uint8),
                status_classes=tuple(str(x) for x in z["status_class_names"].tolist()),
                status_lab_centers=z["status_lab_centers"].astype(np.float32),
                status_max_lab_dists=z["status_max_lab_dists"].astype(np.float32),
                status_hue_bounds=z["status_hue_bounds"].astype(np.float32),
                status_glyphs_24=z["status_glyphs_24"].astype(np.uint8),
                meta=meta,
            )
            _BANK_CACHE[target] = bank
            return bank


def _hp_feat_map(bgr: np.ndarray) -> tuple[np.ndarray, int]:
    """Contrast map in [-1, 1] isolating white strokes (+1) & dark outline (-1), suppressing colored HP bar."""
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    s_ch, v_ch = hsv[:, :, 1], hsv[:, :, 2]
    white_px = int(((v_ch >= 180) & (s_ch <= 68)).sum())
    v = v_ch.astype(np.float32) / 127.5 - 1.0
    sat_bar = (s_ch >= 95) & (v_ch >= 110)
    v[sat_bar] = -0.35
    return v, white_px


def _match_band_peaks(
    fmap: np.ndarray,
    templates: dict[str, tuple[np.ndarray, np.ndarray]],
    y_lo: int,
    y_hi: int,
    *,
    min_score: float,
    min_dx: float,
) -> list[tuple[float, float, int, int, str]]:
    h, _ = fmap.shape
    band = fmap[max(0, y_lo):min(h, y_hi), :]
    cands: list[tuple[float, float, int, int, str]] = []
    for ch, (tmpl, mask_u8) in templates.items():
        th, tw = tmpl.shape
        if band.shape[0] < th or band.shape[1] < tw:
            continue
        res = cv2.matchTemplate(band, tmpl, cv2.TM_CCOEFF_NORMED, mask=mask_u8)
        res = np.nan_to_num(res, nan=-1.0, posinf=-1.0, neginf=-1.0)
        col_max = res.max(axis=0)
        n = len(col_max)
        for x in range(n):
            sc = float(col_max[x])
            if sc < min_score:
                continue
            lo = max(0, x - 3)
            hi = min(n, x + 4)
            if sc >= float(col_max[lo:hi].max()) - 1e-6:
                cands.append((sc, x + tw * 0.5, x, x + tw, ch))
    cands.sort(key=lambda t: -t[0])
    kept: list[tuple[float, float, int, int, str]] = []
    for item in cands:
        if any(abs(item[1] - k[1]) < min_dx for k in kept):
            continue
        kept.append(item)
    kept.sort(key=lambda t: t[1])
    return kept


def read_exact_hp_deterministic(
    hp_roi: np.ndarray,
    *,
    known_max_hps: set[int] | None = None,
    bank: HudTemplateBank | None = None,
    min_conf: float = 0.72,
) -> tuple[int | None, int | None, float]:
    """Deterministically decode player exact HP (`cur/mx`) from `card.hp_text` without OCR."""
    if hp_roi is None or hp_roi.size == 0:
        return None, None, 0.0
    bank = bank or load_hud_template_bank()
    if bank is None:
        return None, None, 0.0

    work = hp_roi
    if abs(work.shape[1] - bank.mine_wh[0]) > 3 or abs(work.shape[0] - bank.mine_wh[1]) > 2:
        work = cv2.resize(work, bank.mine_wh, interpolation=cv2.INTER_AREA)
    fmap, white_px = _hp_feat_map(work)
    if white_px < 18:
        return None, None, 0.0

    h, w = fmap.shape
    l_y0, l_y1 = bank.meta["hp_template_params"]["large_band_y"]["mine"]
    s_y0, s_y1 = bank.meta["hp_template_params"]["small_band_y"]["mine"]
    l_y1 = min(h, max(l_y1, h))
    s_y1 = min(h, max(s_y1, h))

    slash_peaks = _match_band_peaks(
        fmap, {"/": bank.slash_tmpl}, s_y0, s_y1, min_score=0.60, min_dx=5.0
    )
    if not slash_peaks:
        return None, None, 0.0
    slash_r = [p for p in slash_peaks if p[1] >= w * 0.35] or slash_peaks
    sp = max(slash_r, key=lambda p: p[0])
    s_xc = sp[1]

    # Left of '/' -> 1..3 large digits (current HP)
    left_end = min(w, int(round(s_xc)) + 4)
    left_peaks = _match_band_peaks(
        fmap[:, :left_end], bank.large_digits, l_y0, l_y1, min_score=0.65, min_dx=9.0
    )
    if not left_peaks:
        return None, None, 0.0
    cur_digits: list[tuple[float, float, int, int, str]] = []
    prev_xc = s_xc
    for p in reversed(left_peaks):
        if p[1] < s_xc - 6.0 and (prev_xc - p[1]) <= 26.0:
            cur_digits.append(p)
            prev_xc = p[1]
        elif cur_digits:
            break
    cur_digits.reverse()
    if not (1 <= len(cur_digits) <= 3):
        return None, None, 0.0

    # Right of '/' -> 2..3 small digits (max HP)
    rx_off = max(0, int(round(s_xc)) - 3)
    right_peaks = _match_band_peaks(
        fmap[:, rx_off:], bank.small_digits, s_y0, s_y1, min_score=0.64, min_dx=5.5
    )
    mx_digits: list[tuple[float, float, int, int, str]] = []
    prev_xc = s_xc
    for p in right_peaks:
        abs_xc = p[1] + rx_off
        if abs_xc <= s_xc + 4.0:
            continue
        if (abs_xc - prev_xc) <= 18.0:
            mx_digits.append((p[0], abs_xc, p[2] + rx_off, p[3] + rx_off, p[4]))
            prev_xc = abs_xc
        elif mx_digits:
            break
    if not (2 <= len(mx_digits) <= 3):
        return None, None, 0.0

    cur = int("".join(p[4] for p in cur_digits))
    mx = int("".join(p[4] for p in mx_digits))
    conf = min([sp[0]] + [p[0] for p in cur_digits] + [p[0] for p in mx_digits])
    if conf < min_conf:
        return None, None, conf
    if not (0 <= cur <= mx <= 999):
        return None, None, 0.0
    if known_max_hps and mx not in known_max_hps:
        return None, None, 0.0
    return cur, mx, conf


def read_percent_hp_deterministic(
    hp_roi: np.ndarray,
    *,
    bank: HudTemplateBank | None = None,
    min_conf: float = 0.72,
) -> tuple[int | None, float]:
    """Deterministically decode opponent percentage HP (`pct%`) from `card.hp_text` without OCR."""
    if hp_roi is None or hp_roi.size == 0:
        return None, 0.0
    bank = bank or load_hud_template_bank()
    if bank is None:
        return None, 0.0

    work = hp_roi
    if abs(work.shape[1] - bank.foe_wh[0]) > 3 or abs(work.shape[0] - bank.foe_wh[1]) > 2:
        work = cv2.resize(work, bank.foe_wh, interpolation=cv2.INTER_AREA)
    fmap, white_px = _hp_feat_map(work)
    if white_px < 14:
        return None, 0.0

    h, w = fmap.shape
    l_y0, l_y1 = bank.meta["hp_template_params"]["large_band_y"]["foe"]
    s_y0, s_y1 = bank.meta["hp_template_params"]["small_band_y"]["foe"]
    l_y1 = min(h, max(l_y1, h))
    s_y1 = min(h, max(s_y1, h))

    pct_peaks = _match_band_peaks(
        fmap, {"%": bank.pct_tmpl}, s_y0, s_y1, min_score=0.60, min_dx=8.0
    )
    if not pct_peaks:
        return None, 0.0
    pp = max(pct_peaks, key=lambda p: p[0])
    p_xc = pp[1]

    left_end = min(w, int(round(p_xc)) + 4)
    left_peaks = _match_band_peaks(
        fmap[:, :left_end], bank.large_digits, l_y0, l_y1, min_score=0.65, min_dx=9.0
    )
    if not left_peaks:
        return None, 0.0
    digits: list[tuple[float, float, int, int, str]] = []
    prev_xc = p_xc
    for p in reversed(left_peaks):
        if p[1] < p_xc - 8.0 and (prev_xc - p[1]) <= 26.0:
            digits.append(p)
            prev_xc = p[1]
        elif digits:
            break
    digits.reverse()
    if not (1 <= len(digits) <= 3):
        return None, 0.0

    pct = int("".join(p[4] for p in digits))
    conf = min([pp[0]] + [p[0] for p in digits])
    if conf < min_conf or not (0 <= pct <= 100):
        return None, 0.0
    return pct, conf


# Precomputed geometric masks inside a 36x36 centered status badge crop
_YY36, _XX36 = np.mgrid[0:36, 0:36] - 17.5
_RR36 = np.hypot(_XX36, _YY36)
_INNER_36 = _RR36 <= 10.5
_NAVY_RING_36 = (_RR36 >= 8.5) & (_RR36 <= 13.0)
_LOWER_NAVY_RING_36 = _NAVY_RING_36 & (_YY36 >= 2.0)
_UPPER_DOME_36 = (_RR36 >= 13.0) & (_RR36 <= 16.8) & (_YY36 <= -3.0)


def _hue_in_bounds(hue_val: float, row: np.ndarray) -> bool:
    if row[0] <= hue_val <= row[1]:
        return True
    if row[2] >= 0.0 and row[2] <= hue_val <= row[3]:
        return True
    return False


def detect_status_badge(
    frame: np.ndarray,
    card_layout: layout.SlotCardLayout,
    *,
    bank: HudTemplateBank | None = None,
) -> tuple[str | None, float]:
    """Detect the official circular top-shoulder status badge on a Champions HUD slot card.

    Returns `(status_name, confidence)` where `status_name` is:
      - `"Burned"`, `"Paralyzed"`, `"Asleep"`, `"Frozen"`, or `"Poisoned"` when a circular
        status badge is detected and classified;
      - `"Healthy"` when the shoulder region is confirmed free of any circular status badge;
      - `None` when the template bank is unavailable or a circular badge is present whose color
        falls outside calibrated classes.
    """
    bank = bank or load_hud_template_bank()
    if bank is None:
        return None, 0.0

    roi = card_layout.status_badge.slice_frame(frame)
    if roi is None or roi.size == 0:
        return None, 0.0
    if (roi.shape[1], roi.shape[0]) != bank.badge_wh:
        roi = cv2.resize(roi, bank.badge_wh, interpolation=cv2.INTER_AREA)

    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    v_map = hsv[:, :, 2].astype(np.float32) / 127.5 - 1.0
    sb = bank.meta["status_badge"]
    sz = bank.status_ring_tmpl.shape[0]
    if v_map.shape[0] < sz or v_map.shape[1] < sz:
        return None, 0.0

    res = cv2.matchTemplate(v_map, bank.status_ring_tmpl, cv2.TM_CCOEFF_NORMED, mask=bank.status_ring_mask)
    res = np.nan_to_num(res, nan=-1.0, posinf=-1.0, neginf=-1.0)
    _, ring_score, _, max_loc = cv2.minMaxLoc(res)
    if float(ring_score) < float(sb["min_ring_score"]):
        return "Healthy", 1.0 - max(0.0, float(ring_score))

    # Extract centered 36x36 badge crop around detected ring peak
    cx = max_loc[0] + (sz - 1) // 2
    cy = max_loc[1] + (sz - 1) // 2
    x0, y0 = cx - 18, cy - 18
    x1, y1 = x0 + 36, y0 + 36
    rh, rw = roi.shape[:2]
    if x0 < 0 or y0 < 0 or x1 > rw or y1 > rh:
        crop = np.zeros((36, 36, 3), dtype=np.uint8)
        sx0, sy0 = max(0, x0), max(0, y0)
        sx1, sy1 = min(rw, x1), min(rh, y1)
        crop[sy0 - y0:sy1 - y0, sx0 - x0:sx1 - x0] = roi[sy0:sy1, sx0:sx1]
    else:
        crop = roi[y0:y1, x0:x1]

    chsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    h_c, s_c, v_c = chsv[:, :, 0], chsv[:, :, 1], chsv[:, :, 2]

    # Gate 1: Bright white circular dome above card top border
    dome_white = float(((v_c[_UPPER_DOME_36] >= 175) & (s_c[_UPPER_DOME_36] <= 80)).mean())
    if dome_white < 0.35:
        return "Healthy", 0.90

    # Gate 2: Solid dark-navy circular interior (critical: healthy cards are magenta/indigo on lower half!)
    is_navy = (h_c >= 98) & (h_c <= 148) & (s_c >= 38) & (v_c <= 118)
    navy_ring_frac = float(is_navy[_NAVY_RING_36].mean())
    lower_navy_frac = float(is_navy[_LOWER_NAVY_RING_36].mean())
    if navy_ring_frac < float(sb["min_navy_ring_frac"]) or lower_navy_frac < float(sb["min_lower_navy_frac"]):
        return "Healthy", 0.90

    # Gate 3: Glowing colored inner status symbol (r <= 10.5)
    icon_mask = _INNER_36 & (v_c >= 125) & (s_c >= 68)
    icon_px = int(icon_mask.sum())
    if icon_px < int(sb["min_icon_pixels"]) or icon_px > 280:
        return "Healthy", 0.85

    # Classify among the 5 status badges by Lab distance + hue guard + 24x24 glyph silhouette IoU/NCC
    clab = cv2.cvtColor(crop, cv2.COLOR_BGR2LAB).astype(np.float32)
    med_lab = np.median(clab[icon_mask], axis=0)
    # Circular median hue (handles red wrap-around at 0/180 for Burned)
    hues_rad = h_c[icon_mask].astype(np.float32) * (2.0 * np.pi / 180.0)
    mean_ang = float(np.arctan2(np.sin(hues_rad).mean(), np.cos(hues_rad).mean()))
    med_hue = (mean_ang * 180.0 / (2.0 * np.pi)) % 180.0

    # 24x24 binary silhouette of inner icon
    obs_glyph24 = ((v_c[6:30, 6:30] >= 125) & _INNER_36[6:30, 6:30]).astype(np.float32)
    obs_norm = float(np.linalg.norm(obs_glyph24))

    best_cls: str | None = None
    best_cost = 1e9
    best_lab_dist = 999.0
    for idx, cls_name in enumerate(bank.status_classes):
        lab_dist = float(np.linalg.norm(med_lab - bank.status_lab_centers[idx]))
        if lab_dist > float(bank.status_max_lab_dists[idx]):
            continue
        hue_ok = _hue_in_bounds(med_hue, bank.status_hue_bounds[idx])
        if not hue_ok and lab_dist > 26.0:
            continue
        ref_g = (bank.status_glyphs_24[idx] > 127).astype(np.float32)
        ref_norm = float(np.linalg.norm(ref_g))
        cos_sim = float((obs_glyph24 * ref_g).sum() / (obs_norm * ref_norm)) if (obs_norm > 0 and ref_norm > 0) else 0.0
        # Combined cost: primarily Lab color distance, gently rewarded by silhouette cosine similarity
        cost = lab_dist - 18.0 * cos_sim
        if cost < best_cost:
            best_cost = cost
            best_cls = cls_name
            best_lab_dist = lab_dist

    if best_cls is None:
        return None, 0.0
    conf = max(0.5, min(0.99, 1.0 - best_lab_dist / 80.0))
    return best_cls, conf
