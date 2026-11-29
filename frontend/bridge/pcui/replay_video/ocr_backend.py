"""Fast, swappable OCR backend combining PP-OCRv4 rec-only models with full-det fallback.

Architecture notes for downstream desktop/wrapper reuse:
  - Uses pinned local PP-OCRv4 mobile rec models (`ch_PP-OCRv4_rec_mobile.onnx`,
    `en_PP-OCRv4_rec_mobile.onnx`) when available (~20 ms/line on CPU, 25x faster than full DBNet
    detection) for fixed-position HUD fields and line-segmented battle captions.
  - Applies dark-background suppression around white outlined battle captions so vibrant 3D arena
    particle effects never corrupt glyph recognition.
  - Falls back cleanly to standard `RapidOCR(use_cls=False)` when rec-only models are absent.
"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np


@dataclass(frozen=True)
class OcrSpan:
    text: str
    confidence: float
    box: tuple[tuple[float, float], ...]


def _default_rec_model_dir() -> Path | None:
    env = os.environ.get("QD_TEAM_OCR_MODELS", "").strip()
    if env:
        p = Path(env).expanduser()
        if p.is_dir():
            return p
    here = Path(__file__).resolve()
    for parent in here.parents:
        cand = parent / ".cache" / "team-ocr-models"
        if (cand / "ch_PP-OCRv4_rec_mobile.onnx").is_file():
            return cand
    return None


def suppress_battle_bg(roi_bgr: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Isolate white and highlighted (yellow crit/super-effective) dark-outlined game text.

    Keeps original antialiased pixels within a 3 px halo of confirmed text strokes and darkens
    distant arena background pixels to dark charcoal, preserving glyph fidelity while eliminating
    stage-light false edges.
    """
    hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
    # White glyph core + official bright yellow highlight text (e.g. "击中了 ... 要害！", "效果绝佳！")
    white = (hsv[:, :, 2] >= 200) & (hsv[:, :, 1] <= 58)
    yellow_hi = (hsv[:, :, 2] >= 215) & (hsv[:, :, 0] >= 20) & (hsv[:, :, 0] <= 36) & (hsv[:, :, 1] >= 130)
    mask = (white | yellow_hi).astype(np.uint8)
    # Keep pixels near text strokes (preserves dark outline + antialiasing)
    halo = cv2.dilate(mask, np.ones((7, 7), np.uint8), iterations=1)
    cleaned = np.full_like(roi_bgr, 18)
    cleaned[halo > 0] = roi_bgr[halo > 0]
    return cleaned, mask


def segment_white_text_lines_with_boxes(
    roi_bgr: np.ndarray,
    *,
    min_row_pixels: int = 8,
    min_line_height: int = 9,
    max_line_height: int = 44,
    suppress_bg: bool = True,
) -> tuple[list[np.ndarray], np.ndarray, list[tuple[int, int, int, int]]]:
    """Split a battle caption or HUD ROI into tight horizontal text-line crops and `(y0, y1, x0, x1)` boxes."""
    if suppress_bg:
        cleaned, white = suppress_battle_bg(roi_bgr)
    else:
        hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
        cleaned = roi_bgr
        white = ((hsv[:, :, 2] >= 195) & (hsv[:, :, 1] <= 65)).astype(np.uint8)
    row_sum = white.sum(axis=1)
    h, w = roi_bgr.shape[:2]

    bands: list[tuple[int, int]] = []
    in_band = False
    y0 = 0
    for y, cnt in enumerate(row_sum):
        if cnt >= min_row_pixels and not in_band:
            in_band = True
            y0 = y
        elif cnt < min_row_pixels and in_band:
            in_band = False
            if y - y0 >= min_line_height:
                bands.append((y0, y))
    if in_band and h - y0 >= min_line_height:
        bands.append((y0, h))

    # Split abnormally tall merged bands (two tight lines touching at outline) at local row minimum
    split_bands: list[tuple[int, int]] = []
    for by0, by1 in bands:
        if by1 - by0 > max_line_height:
            mid_lo = by0 + (by1 - by0) // 3
            mid_hi = by1 - (by1 - by0) // 3
            cut = mid_lo + int(np.argmin(row_sum[mid_lo:mid_hi]))
            if cut - by0 >= min_line_height:
                split_bands.append((by0, cut))
            if by1 - cut >= min_line_height:
                split_bands.append((cut, by1))
        else:
            split_bands.append((by0, by1))

    crops: list[np.ndarray] = []
    boxes: list[tuple[int, int, int, int]] = []
    src = cleaned if suppress_bg else roi_bgr
    for by0, by1 in split_bands:
        col_sum = white[by0:by1, :].sum(axis=0)
        xs = np.where(col_sum > 0)[0]
        if len(xs) < 10:
            continue
        pad_y = 5
        pad_x = 8
        cy0 = max(0, by0 - pad_y)
        cy1 = min(h, by1 + pad_y)
        cx0 = max(0, int(xs[0]) - pad_x)
        cx1 = min(w, int(xs[-1]) + pad_x)
        if cx1 - cx0 >= 14 and cy1 - cy0 >= 12:
            crops.append(src[cy0:cy1, cx0:cx1])
            boxes.append((by0, by1, int(xs[0]), int(xs[-1])))
    return crops, white, boxes


def segment_white_text_lines(
    roi_bgr: np.ndarray,
    *,
    min_row_pixels: int = 8,
    min_line_height: int = 9,
    max_line_height: int = 44,
    suppress_bg: bool = True,
) -> tuple[list[np.ndarray], np.ndarray]:
    """Split a battle caption or HUD ROI into tight horizontal text-line crops (~0.2 ms)."""
    crops, white, _ = segment_white_text_lines_with_boxes(
        roi_bgr,
        min_row_pixels=min_row_pixels,
        min_line_height=min_line_height,
        max_line_height=max_line_height,
        suppress_bg=suppress_bg,
    )
    return crops, white


class OcrBackend:
    """Thread-safe OCR facade with fast rec-only primary path and full det+rec fallback."""

    def __init__(self, *, model_dir: Path | None = None, threads: int = 2) -> None:
        self._lock = threading.Lock()
        self._model_dir = model_dir if model_dir is not None else _default_rec_model_dir()
        self._threads = max(1, int(threads))
        self._rec_ch: Any | None = None
        self._rec_en: Any | None = None
        self._full_det: Any | None = None
        self.call_count: int = 0

    def _get_rec(self, lang: str = "ch") -> Any | None:
        with self._lock:
            if lang == "en" and self._rec_en is not None:
                return self._rec_en
            if lang != "en" and self._rec_ch is not None:
                return self._rec_ch
            if self._model_dir is None:
                return None
            fname = "en_PP-OCRv4_rec_mobile.onnx" if lang == "en" else "ch_PP-OCRv4_rec_mobile.onnx"
            mpath = self._model_dir / fname
            if not mpath.is_file():
                return None
            from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
            eng = RapidOCR(
                use_det=False,
                use_cls=False,
                rec_model_path=str(mpath),
                intra_op_num_threads=self._threads,
                inter_op_num_threads=1,
            )
            if lang == "en":
                self._rec_en = eng
            else:
                self._rec_ch = eng
            return eng

    def _get_full(self) -> Any:
        with self._lock:
            if self._full_det is None:
                from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
                self._full_det = RapidOCR(
                    use_cls=False,
                    intra_op_num_threads=self._threads,
                    inter_op_num_threads=1,
                )
            return self._full_det

    def rec_lines(self, crops: list[np.ndarray], *, lang: str = "ch", min_conf: float = 0.50) -> list[tuple[str, float]]:
        """Batch-recognize pre-cropped single-line images (~20 ms/line)."""
        valid = [c for c in crops if c is not None and c.size > 0]
        if not valid:
            return []
        rec = self._get_rec(lang)
        if rec is not None:
            with self._lock:
                self.call_count += len(valid)
                rows, _ = rec.text_recognizer(valid)
            return [
                (str(txt).strip(), float(sc))
                for txt, sc in (rows or [])
                if float(sc) >= min_conf and str(txt).strip()
            ]
        # Fallback if rec-only ONNX not available
        out: list[tuple[str, float]] = []
        for crop in valid:
            spans = self.read_spans(crop, min_conf=min_conf)
            if spans:
                out.append((" ".join(s.text for s in spans), min(s.confidence for s in spans)))
        return out

    def read_spans(self, image_bgr: np.ndarray, *, min_conf: float = 0.50, upscale: float = 1.0) -> list[OcrSpan]:
        if image_bgr is None or image_bgr.size == 0:
            return []
        work = image_bgr
        if upscale != 1.0:
            work = cv2.resize(work, None, fx=upscale, fy=upscale, interpolation=cv2.INTER_CUBIC)
        engine = self._get_full()
        with self._lock:
            self.call_count += 1
            raw, _ = engine(work)
        if not raw:
            return []
        out: list[OcrSpan] = []
        for row in raw:
            try:
                conf = float(row[2])
            except (TypeError, ValueError, IndexError):
                continue
            if conf < min_conf:
                continue
            pts = tuple((float(p[0]), float(p[1])) for p in row[0])
            text = str(row[1]).strip()
            if text:
                out.append(OcrSpan(text=text, confidence=conf, box=pts))
        out.sort(key=lambda s: (round(s.box[0][1] / 14.0), s.box[0][0]))
        return out

    def read_text(
        self,
        image_bgr: np.ndarray,
        *,
        min_conf: float = 0.50,
        upscale: float = 1.0,
        join: str = " ",
        lang: str = "ch",
        single_line: bool = True,
    ) -> str:
        """Read text from a tight HUD ROI using fast rec-only when `single_line=True`."""
        if image_bgr is None or image_bgr.size == 0:
            return ""
        if single_line and self._get_rec(lang) is not None:
            crops, _ = segment_white_text_lines(image_bgr, min_row_pixels=3, min_line_height=6, suppress_bg=False)
            targets = crops if crops else [image_bgr]
            if upscale != 1.0:
                targets = [cv2.resize(c, None, fx=upscale, fy=upscale, interpolation=cv2.INTER_CUBIC) for c in targets]
            rows = self.rec_lines(targets, lang=lang, min_conf=min_conf)
            return join.join(t for t, _ in rows).strip() if rows else ""
        spans = self.read_spans(image_bgr, min_conf=min_conf, upscale=upscale)
        return join.join(s.text for s in spans).strip()

    def read_white_outlined_text(self, image_bgr: np.ndarray, *, min_conf: float = 0.52) -> str:
        """Fast caption reader: isolates white outlined strokes and runs batched rec-only."""
        crops, white = segment_white_text_lines(image_bgr, min_row_pixels=7, min_line_height=8, suppress_bg=True)
        if not crops:
            return ""
        rows = self.rec_lines(crops, lang="ch", min_conf=min_conf)
        return " ".join(t for t, _ in rows).strip()
