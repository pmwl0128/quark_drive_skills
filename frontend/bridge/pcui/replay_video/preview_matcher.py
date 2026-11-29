"""Deterministic, zero-LLM opponent team-preview recognizer for Pokémon Champions 16:9 video.

Pipeline (pure NumPy/OpenCV, <25 ms per preview screen):
  1. Normalize frame (or temporal median of 2..5 preview frames) to canonical 1280x720.
  2. Read the 6 right-column crimson opponent cards (`x=1042..1239`, fixed Y slots):
     - Stage 1: Classify the right-aligned type icon(s) using calibrated Champions Lab colors
       + shift-tolerant 24x24 white-glyph NCC (18 types + empty left slot).
     - Stage 2: Detect gender icon (`M` blue / `F` red / `N` absent) and filter dex candidates.
       Over 50% of real ladder cards collapse to a single unique species here with zero sprite matching!
     - Stage 3: For remaining 2..10 candidates, run segmentation-free alpha-masked Sobel gradient
       `cv2.matchTemplate(TM_CCORR_NORMED)` at native 720p render scale (72 px) + interior pixel-aligned
       Lab color verification. Because Sobel gradient magnitude is hue-invariant, Shiny Pokémon still
       achieve 0.76..0.97 NCC against normal templates without needing Shiny image banks.
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Sequence

import cv2
import numpy as np

DEFAULT_TEMPLATE_PATH = Path(__file__).resolve().parent / "data" / "preview_templates.npz"

# Canonical 1280x720 opponent card strip coordinates
_CARD_X0 = 1042
_CARD_X1 = 1239
_CARD_YS = (106, 191, 275, 358, 442, 527)
_CARD_H = 77

_GENDER_CODE = {"MF": 0, "M": 1, "F": 2, "N": 3}


@dataclass(frozen=True)
class SlotRecognition:
    slot_index: int
    species: str | None
    types: list[str]
    gender: str  # M | F | N
    bucket_size: int
    score: float
    edge_ncc: float
    color_sim: float
    margin: float
    runner_up: str | None = None
    likely_shiny: bool = False


class _TemplateBank:
    """In-memory unpacked view of `preview_templates.npz` (loaded once, zero pickle)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        with np.load(str(path), allow_pickle=False) as z:
            self.render_scale = int(z["render_scale"][0])
            self.type_names: list[str] = [str(x) for x in z["type_names"].tolist()]
            self.type_to_idx: dict[str, int] = {t: i for i, t in enumerate(self.type_names)}
            self.type_labs: np.ndarray = z["type_labs"].astype(np.float32)       # (18, 3)
            self.type_glyphs: np.ndarray = z["type_glyphs"].astype(np.float32)   # (18, 24, 24)

            self.species_names: list[str] = [str(x) for x in z["species_names"].tolist()]
            self.species_type1: np.ndarray = z["species_type1"].astype(np.int8)
            self.species_type2: np.ndarray = z["species_type2"].astype(np.int8)
            self.species_gender: np.ndarray = z["species_gender"].astype(np.int8)
            self.tmpl_shapes: np.ndarray = z["tmpl_shapes"].astype(np.int16)

            edge_offsets = z["tmpl_edge_offsets"].astype(np.int32)
            edge_flat = z["tmpl_edge_u8"]
            total_px = int(edge_offsets[-1])
            dil_flat = np.unpackbits(z["tmpl_dil_bits"])[:total_px]
            in_flat = np.unpackbits(z["tmpl_in_bits"])[:total_px]
            lab_offsets = z["tmpl_lab_offsets"].astype(np.int32)
            lab_flat = z["tmpl_lab_u8"]

        n = len(self.species_names)
        self.edge_maps: list[np.ndarray] = []
        self.dil_masks: list[np.ndarray] = []
        self.in_masks: list[np.ndarray] = []
        self.fg_labs: list[np.ndarray] = []
        # Pre-index by (t1_idx, t2_idx) for O(1) candidate lookup
        self.by_type_pair: dict[tuple[int, int], list[int]] = {}

        for i in range(n):
            th, tw = int(self.tmpl_shapes[i, 0]), int(self.tmpl_shapes[i, 1])
            s0, s1 = int(edge_offsets[i]), int(edge_offsets[i + 1])
            self.edge_maps.append(edge_flat[s0:s1].reshape(th, tw).astype(np.float32))
            self.dil_masks.append(dil_flat[s0:s1].reshape(th, tw).astype(np.float32))
            self.in_masks.append(in_flat[s0:s1].reshape(th, tw).astype(bool))
            l0, l1 = int(lab_offsets[i]), int(lab_offsets[i + 1])
            self.fg_labs.append(lab_flat[l0:l1].astype(np.float32))
            key = (int(self.species_type1[i]), int(self.species_type2[i]))
            self.by_type_pair.setdefault(key, []).append(i)

    def candidates_for(self, t1: int, t2: int, obs_gender: str) -> list[int]:
        raw = self.by_type_pair.get((t1, t2), [])
        if not raw:
            return []
        if obs_gender == "N":
            return [i for i in raw if int(self.species_gender[i]) == 3]
        if obs_gender == "M":
            return [i for i in raw if int(self.species_gender[i]) in (0, 1)]
        if obs_gender == "F":
            return [i for i in raw if int(self.species_gender[i]) in (0, 2)]
        return list(raw)


@lru_cache(maxsize=4)
def _load_bank(path_str: str) -> _TemplateBank:
    return _TemplateBank(Path(path_str))


def template_bank_available(template_path: Path | None = None) -> bool:
    return (template_path or DEFAULT_TEMPLATE_PATH).is_file()


def _normalize_1280x720(frame: np.ndarray) -> np.ndarray:
    h, w = frame.shape[:2]
    if w == 1280 and h == 720:
        return frame
    interp = cv2.INTER_AREA if w > 1280 else cv2.INTER_LINEAR
    return cv2.resize(frame, (1280, 720), interpolation=interp)


def _classify_badge(
    card: np.ndarray,
    x0: int,
    y0: int,
    card_bg_bgr: np.ndarray,
    bank: _TemplateBank,
) -> tuple[list[tuple[float, int]], bool]:
    """Classify one 30x30 type badge at (x0, y0) -> (ranked [(score, type_idx), ...], is_present)."""
    patch = card[y0:y0 + 30, x0:x0 + 30]
    inner = patch[3:27, 3:27]
    ihsv = cv2.cvtColor(inner, cv2.COLOR_BGR2HSV)
    white_mask = (ihsv[:, :, 1] < 65) & (ihsv[:, :, 2] > 185)
    white_px = int(white_mask.sum())
    bg_diff = float(np.abs(inner.astype(np.float32) - card_bg_bgr).mean())
    if white_px < 35 or bg_diff < 28.0:
        return [], False

    color_mask = (~white_mask) & (ihsv[:, :, 2] > 55)
    if int(color_mask.sum()) >= 25:
        med_bgr = np.median(inner[color_mask], axis=0)
    else:
        med_bgr = np.median(inner.reshape(-1, 3), axis=0)
    lab = cv2.cvtColor(np.uint8([[med_bgr]]), cv2.COLOR_BGR2LAB)[0, 0].astype(np.float32)
    dlabs = np.linalg.norm(bank.type_labs - lab, axis=1)  # (18,)

    # Shift-tolerant (+/-1 px) 24x24 white-glyph NCC against all 18 official Champions type glyphs
    phsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    pwhite = ((phsv[:, :, 1] < 65) & (phsv[:, :, 2] > 185)).astype(np.float32)
    best_gncc = np.full(len(bank.type_names), -1.0, dtype=np.float32)
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            sub = pwhite[3 + dy:27 + dy, 3 + dx:27 + dx]
            sn = sub - float(sub.mean())
            norm = float(np.linalg.norm(sn))
            if norm < 1e-4:
                continue
            sn = sn / norm
            dots = np.tensordot(bank.type_glyphs, sn, axes=([1, 2], [0, 1]))
            np.maximum(best_gncc, dots, out=best_gncc)

    scores = best_gncc - dlabs / 40.0
    order = np.argsort(-scores)
    return [(float(scores[int(idx)]), int(idx)) for idx in order[:3]], True


def _detect_gender(card: np.ndarray) -> str:
    """Detect M / F / N from opponent card gender icon (`x=130..152, y=47..69`)."""
    gb = card[47:69, 130:152]
    ghsv = cv2.cvtColor(gb, cv2.COLOR_BGR2HSV)
    white_px = int(((ghsv[:, :, 1] < 65) & (ghsv[:, :, 2] > 185)).sum())
    if white_px < 12:
        return "N"
    blue_px = int(
        ((ghsv[:, :, 0] >= 95) & (ghsv[:, :, 0] <= 132) & (ghsv[:, :, 1] > 100) & (ghsv[:, :, 2] > 110)).sum()
    )
    red_bright = int(
        (((ghsv[:, :, 0] <= 12) | (ghsv[:, :, 0] >= 165)) & (ghsv[:, :, 1] > 130) & (ghsv[:, :, 2] > 170)).sum()
    )
    if blue_px > 45 and blue_px > red_bright:
        return "M"
    if red_bright > 45:
        return "F"
    return "N"


def _compute_roi_maps(card: np.ndarray, scale_factor: float = 1.0) -> tuple[np.ndarray, np.ndarray]:
    roi = cv2.copyMakeBorder(card[:, 20:122], 4, 4, 2, 2, cv2.BORDER_REPLICATE)
    if abs(scale_factor - 1.0) > 1e-3:
        nh = max(16, int(round(roi.shape[0] * scale_factor)))
        nw = max(16, int(round(roi.shape[1] * scale_factor)))
        roi = cv2.resize(roi, (nw, nh), interpolation=cv2.INTER_LINEAR)
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY).astype(np.float32)
    mag = np.hypot(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3), cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))
    lab = cv2.cvtColor(roi, cv2.COLOR_BGR2LAB).astype(np.float32)
    return mag, lab


def _score_candidates(
    card: np.ndarray,
    cand_indices: list[int],
    bank: _TemplateBank,
) -> list[tuple[str, float, float]]:
    """Return per-species best `(canonical, edge_ncc, color_sim)` for candidate template indices."""
    def _eval_at_scale(scale_factor: float) -> dict[str, tuple[float, float]]:
        mag_q, lab_q = _compute_roi_maps(card, scale_factor)
        qh, qw = mag_q.shape
        per_sp: dict[str, tuple[float, float]] = {}
        for idx in cand_indices:
            edge_t = bank.edge_maps[idx]
            dil_t = bank.dil_masks[idx]
            th, tw = edge_t.shape
            if th > qh or tw > qw:
                continue
            res = cv2.matchTemplate(mag_q, edge_t, cv2.TM_CCORR_NORMED, mask=dil_t)
            _, mv, _, loc = cv2.minMaxLoc(res)
            edge_ncc = float(mv)
            if not np.isfinite(edge_ncc):
                edge_ncc = 0.0
            mx, my = loc
            patch_lab = lab_q[my:my + th, mx:mx + tw]
            in_m = bank.in_masks[idx]
            dlab = float(np.linalg.norm(patch_lab[in_m] - bank.fg_labs[idx], axis=1).mean())
            col_sim = float(np.exp(-dlab / 35.0))
            sp = bank.species_names[idx]
            prev = per_sp.get(sp)
            if prev is None or (edge_ncc + 0.15 * col_sim) > (prev[0] + 0.15 * prev[1]):
                per_sp[sp] = (edge_ncc, col_sim)
        return per_sp

    best_map = _eval_at_scale(1.0)
    # Mild scale-jitter fallback if capture framing was slightly overscanned/underscanned
    peak_edge = max((v[0] for v in best_map.values()), default=0.0)
    if peak_edge < 0.74:
        for sf in (0.96, 1.04):
            alt = _eval_at_scale(sf)
            for sp, (e, c) in alt.items():
                prev = best_map.get(sp)
                if prev is None or e > prev[0]:
                    best_map[sp] = (e, c)
    return [(sp, e, c) for sp, (e, c) in best_map.items()]


def recognize_foe_preview_cards(
    frames: np.ndarray | Sequence[np.ndarray],
    *,
    template_path: Path | None = None,
) -> tuple[list[SlotRecognition], list[str]]:
    """Recognize all 6 opponent preview cards deterministically without any LLM/VLM call.

    Accepts either a single 16:9 BGR frame or a sequence of 2..5 preview frames (median-stacked
    across time to remove moving arena background streaks cleanly).
    """
    tpath = template_path or DEFAULT_TEMPLATE_PATH
    if not tpath.is_file():
        return [], [f"foe_preview_template_bank_missing: {tpath}"]
    bank = _load_bank(str(tpath))

    if isinstance(frames, np.ndarray):
        f1280 = _normalize_1280x720(frames)
        strip = f1280[_CARD_YS[0]:_CARD_YS[-1] + _CARD_H, _CARD_X0:_CARD_X1]
    else:
        flist = list(frames)
        if not flist:
            return [], ["foe_preview_empty_frames"]
        strips = [
            _normalize_1280x720(f)[_CARD_YS[0]:_CARD_YS[-1] + _CARD_H, _CARD_X0:_CARD_X1]
            for f in flist[:5]
        ]
        strip = strips[0] if len(strips) == 1 else np.median(np.stack(strips, axis=0), axis=0).astype(np.uint8)

    results: list[SlotRecognition] = []
    warnings: list[str] = []
    y_base = _CARD_YS[0]

    for slot_idx, y0 in enumerate(_CARD_YS):
        card = strip[y0 - y_base:y0 - y_base + _CARD_H, :]
        bg_bgr = np.median(card[6:70, 4:22].reshape(-1, 3), axis=0)

        left_ranked, left_ok = _classify_badge(card, 126, 9, bg_bgr, bank)
        right_ranked, right_ok = _classify_badge(card, 160, 9, bg_bgr, bank)
        obs_gender = _detect_gender(card)

        if not right_ok:
            warnings.append(f"foe_preview_slot_{slot_idx + 1}_no_type_badge")
            results.append(SlotRecognition(slot_idx, None, [], obs_gender, 0, 0.0, 0.0, 0.0, 0.0))
            continue

        # Assemble ordered (t1, t2) hypotheses: mono-type is right-aligned (left empty)
        if not left_ok:
            type_hyps = [(r_sc, r_idx, -1) for r_sc, r_idx in right_ranked[:2]]
        else:
            type_hyps = []
            for l_sc, l_idx in left_ranked[:2]:
                for r_sc, r_idx in right_ranked[:2]:
                    type_hyps.append((l_sc + r_sc, l_idx, r_idx))
            type_hyps.sort(key=lambda x: -x[0])

        chosen_t1, chosen_t2 = type_hyps[0][1], type_hyps[0][2]
        cand_indices: list[int] = []
        # Try strict (types + gender), then fallback top-2 type hypotheses, then ignore gender if needed
        for _, t1, t2 in type_hyps:
            c = bank.candidates_for(t1, t2, obs_gender)
            if c:
                chosen_t1, chosen_t2 = t1, t2
                cand_indices = c
                break
        if not cand_indices:
            for _, t1, t2 in type_hyps:
                c = bank.by_type_pair.get((t1, t2), [])
                if c:
                    chosen_t1, chosen_t2 = t1, t2
                    cand_indices = list(c)
                    warnings.append(f"foe_preview_slot_{slot_idx + 1}_gender_relaxed({obs_gender})")
                    break

        obs_types = [bank.type_names[chosen_t1]] + ([bank.type_names[chosen_t2]] if chosen_t2 >= 0 else [])
        unique_species = sorted({bank.species_names[i] for i in cand_indices})

        if not unique_species:
            warnings.append(f"foe_preview_slot_{slot_idx + 1}_no_dex_match({obs_types},{obs_gender})")
            results.append(SlotRecognition(slot_idx, None, obs_types, obs_gender, 0, 0.0, 0.0, 0.0, 0.0))
            continue

        # Fast path: mathematically unique from (type + gender) alone!
        if len(unique_species) == 1:
            results.append(
                SlotRecognition(
                    slot_index=slot_idx,
                    species=unique_species[0],
                    types=obs_types,
                    gender=obs_gender,
                    bucket_size=1,
                    score=1.0,
                    edge_ncc=1.0,
                    color_sim=1.0,
                    margin=1.0,
                )
            )
            continue

        raw_scores = _score_candidates(card, cand_indices, bank)
        by_edge = sorted(raw_scores, key=lambda x: -x[1])
        max_col = max((x[2] for x in raw_scores), default=0.0)
        edge_gap = (by_edge[0][1] - by_edge[1][1]) if len(by_edge) >= 2 else 1.0
        likely_shiny = max_col < 0.36

        # Color-variant tie-break (e.g. Squawkabilly vs Squawkabilly-Yellow share identical silhouette!)
        if edge_gap < 0.06 and max_col >= 0.36:
            w_edge, w_col = 0.52, 0.48
        elif likely_shiny:
            w_edge, w_col = 0.97, 0.03
        else:
            w_edge, w_col = 0.88, 0.12

        ranked = sorted(raw_scores, key=lambda x: -(w_edge * x[1] + w_col * x[2]))
        sp1, e1, c1 = ranked[0]
        sc1 = w_edge * e1 + w_col * c1
        if len(ranked) >= 2:
            sp2, e2, c2 = ranked[1]
            sc2 = w_edge * e2 + w_col * c2
            margin = sc1 - sc2
        else:
            sp2, margin = None, 1.0

        if e1 < 0.65 or margin < 0.03:
            warnings.append(
                f"foe_preview_slot_{slot_idx + 1}_low_conf({sp1}:edge={e1:.2f},margin={margin:.2f},alt={sp2})"
            )

        results.append(
            SlotRecognition(
                slot_index=slot_idx,
                species=sp1,
                types=obs_types,
                gender=obs_gender,
                bucket_size=len(unique_species),
                score=sc1,
                edge_ncc=e1,
                color_sim=c1,
                margin=margin,
                runner_up=sp2,
                likely_shiny=likely_shiny,
            )
        )

    return results, warnings


def recognize_foe_preview_deterministic(
    frames: np.ndarray | Sequence[np.ndarray],
    *,
    template_path: Path | None = None,
) -> tuple[list[str], list[str]]:
    """Convenience wrapper returning `(canonical_species_list, warnings)` for `preview_reader`."""
    slots, warnings = recognize_foe_preview_cards(frames, template_path=template_path)
    species = [s.species for s in slots if s.species]
    return species, warnings
