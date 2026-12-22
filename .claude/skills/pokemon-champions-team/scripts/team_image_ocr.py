"""Shared official two-screenshot Pokémon Champions team OCR solver.

Accepts strictly a pair of official six-panel Pokémon Champions team summary screenshots
(one Ability tab + one Stats tab, up to camera-photo distortions) in Chinese, Japanese, or English.
Never outputs nicknames: species and canonical forms are solved jointly from Lv.50 stat math,
nature arrows, visual cues, and the closed Champions dex database.

Architecture (local-first + confidence-gated harnessed VLM refinement):
  1. Pure local OpenCV 2x3 card homography rectification + language-independent tab verification.
  2. Rec-only PP-OCRv6 small ONNX inference via RapidOCR 3.x (single 50-language model, lazily loaded
     with thread bounds; legacy PP-OCRv4 mobile models kept as `QD_OCR_ENGINE=v4` rollback).
  3. Rolling-background glare-tolerant cropping + targeted 2x CLAHE re-read + ASCII tail verification
     for lettered Mega Stones (`X` / `Y` / `Z`).
  4. Closed-vocabulary dex matching (with Japanese dakuten/kana visual-skeleton folding) + exact
     Lv.50 Champions SP math (`0..32`, sum `<= 66`) + gender/sprite-hue form tie-breaking.
  5. Optional confidence-gated crop-level VLM refinement (`deepseek-v4.1-flash`, thinking enabled,
     low reasoning effort) ONLY for low-confidence/missing fields, sending a 2.8x-enlarged labeled
     crop sheet (including left type/item icons) plus the locked species and localized legal choices.
     Gracefully degrades to the local result with warnings whenever VLM is unconfigured or fails.

Images are decoded strictly in memory and never written to disk.
"""
from __future__ import annotations

import base64
from difflib import SequenceMatcher
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Callable
import unicodedata
import urllib.error
import urllib.request

STATS = ('hp', 'atk', 'def', 'spa', 'spd', 'spe')
NATURES = (
    ('Serious', None, None),
    ('Lonely', 'atk', 'def'), ('Brave', 'atk', 'spe'), ('Adamant', 'atk', 'spa'), ('Naughty', 'atk', 'spd'),
    ('Bold', 'def', 'atk'), ('Relaxed', 'def', 'spe'), ('Impish', 'def', 'spa'), ('Lax', 'def', 'spd'),
    ('Timid', 'spe', 'atk'), ('Hasty', 'spe', 'def'), ('Jolly', 'spe', 'spa'), ('Naive', 'spe', 'spd'),
    ('Modest', 'spa', 'atk'), ('Mild', 'spa', 'def'), ('Quiet', 'spa', 'spe'), ('Rash', 'spa', 'spd'),
    ('Calm', 'spd', 'atk'), ('Gentle', 'spd', 'def'), ('Sassy', 'spd', 'spe'), ('Careful', 'spd', 'spa'),
)

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
MAX_IMAGE_DIM = 6000

CANON_W, CANON_H = 1320, 620
CARD_W, CARD_H = 600, 156
CARD_ORIGINS = (
    (40, 90), (680, 90),
    (40, 262), (680, 262),
    (40, 434), (680, 434),
)

ABILITY_BOXES = {
    'species': (0.10, 0.02, 0.46, 0.26),
    'ability': (0.10, 0.27, 0.56, 0.51),
    'item':    (0.10, 0.51, 0.56, 0.77),
    'move0':   (0.65, 0.02, 0.98, 0.26),
    'move1':   (0.65, 0.26, 0.98, 0.50),
    'move2':   (0.65, 0.50, 0.98, 0.74),
    'move3':   (0.65, 0.74, 0.98, 0.98),
}
STAT_BOXES = {
    'actual_hp':  (0.25, 0.24, 0.38, 0.48), 'sp_hp':  (0.40, 0.24, 0.50, 0.48),
    'actual_atk': (0.25, 0.47, 0.38, 0.71), 'sp_atk': (0.40, 0.47, 0.50, 0.71),
    'actual_def': (0.25, 0.70, 0.38, 0.95), 'sp_def': (0.40, 0.70, 0.50, 0.95),
    'actual_spa': (0.72, 0.24, 0.85, 0.48), 'sp_spa': (0.87, 0.24, 0.97, 0.48),
    'actual_spd': (0.72, 0.47, 0.85, 0.71), 'sp_spd': (0.87, 0.47, 0.97, 0.71),
    'actual_spe': (0.72, 0.70, 0.85, 0.95), 'sp_spe': (0.87, 0.70, 0.97, 0.95),
}
STAT_LABEL_BOXES = {
    'atk': (0.10, 0.47, 0.26, 0.71),
    'def': (0.10, 0.70, 0.26, 0.95),
    'spa': (0.57, 0.24, 0.73, 0.48),
    'spd': (0.57, 0.47, 0.73, 0.71),
    'spe': (0.57, 0.70, 0.73, 0.95),
}
STAT_LABEL_REFS = {
    'zh': {'atk': ('攻击', '攻擊'), 'def': ('防御', '防禦'), 'spa': ('特攻',), 'spd': ('特防',), 'spe': ('速度',)},
    'ja': {'atk': ('こうげき',), 'def': ('ぼうぎょ',), 'spa': ('とくこう',), 'spd': ('とくぼう',), 'spe': ('すばやさ',)},
    'en': {'atk': ('attack',), 'def': ('defense',), 'spa': ('spatk', 'sp.atk'), 'spd': ('spdef', 'sp.def'), 'spe': ('speed',)},
}

# Pinned rec models (SHA-256 verified before load). The current engine is RapidOCR 3.x with ONE
# 50-language PP-OCRv6 small model for every language; the legacy RapidOCR 1.2.x engine with three
# PP-OCRv4 mobile models stays readable for a rollback (`QD_OCR_ENGINE=v4`) or an older install.
MODEL_FILE_V6 = ('PP-OCRv6_rec_small.onnx', '6f327246b50388f3c176ae304bd95767ea6dc0c9ae92153ef8cbe210b3c14884')
MODEL_FILES = {
    'en': ('en_PP-OCRv4_rec_mobile.onnx', 'e8770c967605983d1570cdf5352041dfb68fa0c21664f49f47b155abd3e0e318'),
    'ch': ('ch_PP-OCRv4_rec_mobile.onnx', '48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b'),
    'ja': ('japan_PP-OCRv4_rec_mobile.onnx', 'e1075a67dba758ecfc7ebc78a10ae61c95ac8fb66a9c86fab5541e33f085cb7a'),
}

OPENCODE_BASE_URL = 'https://opencode.ai/inference/go/openai/v1'
OPENCODE_MODEL = 'deepseek-v4.1-flash'
USER_AGENT = 'QuarkDrive/1.0'

ERROR_MESSAGES = {
    'need_two_images': '请上传两张官方队伍汇总截图（“能力”页与“状态”页各一张）',
    'invalid_image': '图片格式无法读取或超出大小限制（单张不超过 8 MB）',
    'unsupported_layout': '未能识别到官方六栏队伍界面，请上传游戏内官方队伍的“能力”与“状态”两张完整截图',
    'duplicate_tab': '两张截图为同一页面，请同时上传“能力”页与“状态”页各一张',
    'team_mismatch': '两张截图中的队员不一致，请上传同一队伍、相同顺序的能力页和状态页',
    'unsolved_team': '画面过于模糊或反光严重，无法完整解析六只宝可梦，请重新截图或正对屏幕拍摄后再试',
    'busy': '图片识别服务繁忙，请稍后再试',
    'rate_limited': '图片识别请求过于频繁，请稍后再试',
    'not_configured': '图片识别服务暂未就绪',
}
ERROR_STATUS = {
    'need_two_images': 400,
    'invalid_image': 400,
    'unsupported_layout': 422,
    'duplicate_tab': 422,
    'team_mismatch': 422,
    'unsolved_team': 422,
    'busy': 429,
    'rate_limited': 429,
    'not_configured': 503,
}

_JP_SMALL = str.maketrans('ぁぃぅぇぉゃゅょっゎァィゥェォャュョッヮヵヶ', 'あいうえおやゆよつわアイウエオヤユヨツワカケ')
_JP_VISUAL = str.maketrans({
    'ソ': 'ン', 'ツ': 'シ', '一': 'ー', '卜': 'ト', '口': 'ロ', '八': 'ハ', 'ヘ': 'ハ', 'へ': 'ハ',
    '力': 'カ', '工': 'エ', '二': 'ニ', '夕': 'タ', 'ユ': 'コ', 'ラ': 'ウ',
    '5': 'ら', '0': 'o',
})
# Latin look-alikes the one multilingual model writes inside short kana words (`じしん` read as
# `Uしh`). Folded only when the string also holds kana, so Latin text and dex spellings stay as they are.
_JP_LATIN_LOOKALIKE = str.maketrans({'U': 'し', 'u': 'し', 'h': 'ん', 'n': 'ん', 'N': 'ん'})
_KANA = re.compile(r'[\u3040-\u30ff]')


class TeamOcrError(Exception):
    def __init__(self, code: str, message: str | None = None):
        self.code = code
        self.status = ERROR_STATUS.get(code, 500)
        super().__init__(message or ERROR_MESSAGES.get(code, code))


def default_dex_db() -> Path:
    env = os.environ.get('QD_TEAM_OCR_DEX_DB', '').strip()
    if env:
        return Path(env).expanduser()
    skills_root = os.environ.get('PCUI_SKILLS_ROOT', '').strip()
    if skills_root:
        cand = Path(skills_root).expanduser() / 'pokemon-champions-dex' / 'data' / 'champions_dex.sqlite'
        if cand.is_file():
            return cand
    here = Path(__file__).resolve()
    candidates = [
        here.parents[2] / 'pokemon-champions-dex' / 'data' / 'champions_dex.sqlite',
        here.parent / 'champions_dex.sqlite',
        here.parents[1] / 'data' / 'champions_dex.sqlite',
    ]
    for p in candidates:
        if p.is_file():
            return p
    return candidates[0]


def default_model_dir() -> Path | None:
    env = os.environ.get('QD_TEAM_OCR_MODELS', '').strip()
    if env:
        p = Path(env).expanduser()
        return p if p.is_dir() else None
    here = Path(__file__).resolve()
    # Versioned host directories: v2 holds PP-OCRv6 small, v1 the legacy PP-OCRv4 weights.
    candidates = [
        Path('/var/lib/quark-drive-battle-lab/runtime/ocr-models-v2'),
        Path('/opt/pcweb/runtime/ocr-models-v2'),
        Path('/var/lib/quark-drive-battle-lab/runtime/ocr-models-v1'),
        Path('/opt/pcweb/runtime/ocr-models-v1'),
    ]
    for parent in here.parents:
        cache_dir = parent / '.cache' / 'team-ocr-models'
        if cache_dir.is_dir():
            candidates.insert(0, cache_dir)
            break
    return _pick_model_dir(candidates)


def _pick_model_dir(candidates: list[Path]) -> Path | None:
    legacy = os.environ.get('QD_OCR_ENGINE', '').strip().lower() == 'v4'
    present = [p for p in candidates if p.is_dir()]
    # The first directory an engine can actually run from: weights whose package is missing (v2
    # synced, RapidOCR 3.x not installed) must not hide a usable legacy directory behind them.
    for p in present:
        generation = ocr_generation(p)
        if generation == 'v4' or (generation == 'v6' and not legacy):
            return p
    # Nothing runs: name the first directory that holds weights, so the refusal says what is missing.
    for p in present:
        if (p / MODEL_FILE_V6[0]).is_file() or all((p / fn).is_file() for fn, _ in MODEL_FILES.values()):
            return p
    return None


def _has_module(name: str) -> bool:
    import importlib.util
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _legacy_available(model_dir: Path) -> bool:
    return all((model_dir / fn).is_file() for fn, _ in MODEL_FILES.values()) and _has_module('rapidocr_onnxruntime')


def ocr_generation(model_dir: Path | None) -> str | None:
    """`v6` when the PP-OCRv6 small weights and RapidOCR 3.x are present, else the legacy `v4`;
    `QD_OCR_ENGINE=v4` forces the legacy engine (rollback). None when neither can run.

    Presence only: a package that is found but fails to import, or a damaged weight, shows when the
    engine is built, and `TeamImageOCR` then falls back to the legacy engine."""
    if model_dir is None or not model_dir.is_dir():
        return None
    v6 = (model_dir / MODEL_FILE_V6[0]).is_file() and _has_module('rapidocr')
    v4 = _legacy_available(model_dir)
    if os.environ.get('QD_OCR_ENGINE', '').strip().lower() == 'v4' and v4:
        return 'v4'
    return 'v6' if v6 else 'v4' if v4 else None


class RapidV3Rec:
    """A RapidOCR 3.x rec-only engine in the 1.2.x shape the readers use:
    `text_recognizer(imgs) -> ([(text, score), ...], elapsed)`. Threads are capped by the engine's own
    config (no SessionOptions patching); the model path is explicit, so nothing is ever downloaded."""

    ocr_generation = 'v6'

    def __init__(self, model_path: Path, threads: int = 2):
        from rapidocr import EngineType, LangRec, ModelType, OCRVersion, RapidOCR  # type: ignore[import-not-found]
        from rapidocr.ch_ppocr_rec.typings import TextRecInput  # type: ignore[import-not-found]
        self._input = TextRecInput
        eng = RapidOCR(params={
            'Global.use_det': False, 'Global.use_cls': False, 'Global.use_rec': True,
            'Global.log_level': 'warning',
            'Rec.engine_type': EngineType.ONNXRUNTIME, 'Rec.ocr_version': OCRVersion.PPOCRV6,
            'Rec.model_type': ModelType.SMALL, 'Rec.lang_type': LangRec.CH, 'Rec.model_path': str(model_path),
            'EngineConfig.onnxruntime.intra_op_num_threads': max(1, min(2, int(threads))),
            'EngineConfig.onnxruntime.inter_op_num_threads': 1,
        })
        self._rec = eng._load_rec_model()

    def text_recognizer(self, imgs: list) -> tuple[list[tuple[str, float]], float]:
        if not imgs:
            return [], 0.0
        t0 = time.perf_counter()
        out = self._rec(self._input(img=list(imgs)))
        rows = [(str(t or ''), float(sc or 0.0)) for t, sc in zip(out.txts or (), out.scores or ())]
        return rows, time.perf_counter() - t0


def norm(s: str) -> str:
    s = unicodedata.normalize('NFKC', s or '')
    return re.sub(r'[\s・·\-_。.,，:：\'’"“”()（）]+', '', s).lower()


def clean_ocr_noise(s: str) -> str:
    s = (s or '').strip()
    s = re.sub(r'[。.,，]+$', '', s)
    s = re.sub(r'[ー一\-]{2,}$', '', s)
    return s.strip()


def jp_skeleton(s: str) -> str:
    s = unicodedata.normalize('NFKD', clean_ocr_noise(s))
    s = ''.join(ch for ch in s if ch not in ('\u3099', '\u309a'))
    s = unicodedata.normalize('NFKC', s).translate(_JP_SMALL).translate(_JP_VISUAL)
    if _KANA.search(s):
        s = s.translate(_JP_LATIN_LOOKALIKE)
    out = [chr(ord(ch) - 0x60) if 0x30A1 <= ord(ch) <= 0x30F6 else ch for ch in s]
    folded = ''.join(out).replace('そ', 'ん').replace('つ', 'し').replace('へ', 'は')
    return norm(folded)


def _is_cjk2(s: str) -> bool:
    return len(s) == 2 and all('\u4e00' <= ch <= '\u9fff' for ch in s)


_VISUAL_FONT_CACHE: dict[str, Any] = {}
_VISUAL_TPL_CACHE: dict[tuple[str, str], Any] = {}


def _get_visual_font(lang: str):
    """Lazily locate a bold sans-serif system font matching `lang` (returns None if PIL/font unavailable)."""
    if lang in _VISUAL_FONT_CACHE:
        return _VISUAL_FONT_CACHE[lang]
    font_obj = None
    try:
        from PIL import ImageFont  # type: ignore[import-not-found]
        if lang == 'zh':
            paths = (
                'C:/Windows/Fonts/msyhbd.ttc', 'C:/Windows/Fonts/msyh.ttc', 'C:/Windows/Fonts/simhei.ttf',
                '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc',
                '/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc',
                '/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc',
                '/System/Library/Fonts/PingFang.ttc',
            )
        elif lang == 'ja':
            paths = (
                'C:/Windows/Fonts/meiryob.ttc', 'C:/Windows/Fonts/msgothic.ttc', 'C:/Windows/Fonts/msyhbd.ttc',
                '/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc',
                '/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc',
                '/System/Library/Fonts/Hiragino Sans GB.ttc',
            )
        else:
            paths = (
                'C:/Windows/Fonts/segoeuib.ttf', 'C:/Windows/Fonts/arialbd.ttf', 'C:/Windows/Fonts/msyhbd.ttc',
                '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
                '/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf',
            )
        for fp in paths:
            if os.path.isfile(fp):
                font_obj = ImageFont.truetype(fp, 48)
                break
    except Exception:
        font_obj = None
    _VISUAL_FONT_CACHE[lang] = font_obj
    return font_obj


def _visual_match_legal_label(
    raw_crop,
    candidates: list[str],
    name_map: dict[str, list[str]],
    lang: str,
    *,
    min_score: float = 0.60,
    min_margin: float = 0.12,
) -> tuple[str | None, float, float]:
    """Compare a tight-cropped ability/move ROI against rendered glyphs of ONLY a locked species' legal set.

    Rescues rare CJK/Kana characters that PP-OCRv4 drops or garbles (e.g. Mr. Rime's `蹒跚` vs `除障` / `冰冻之躯`)
    using ink aspect ratio + zero-mean normalized cross-correlation with zero extra ML models.
    Returns `(best_canonical, best_score, margin)` or `(None, 0.0, 0.0)` when ambiguous/unavailable.
    """
    font = _get_visual_font(lang)
    if font is None or not candidates or raw_crop is None or raw_crop.size == 0:
        return None, 0.0, 0.0
    try:
        import cv2
        import numpy as np
        from PIL import Image, ImageDraw  # type: ignore[import-not-found]
    except Exception:
        return None, 0.0, 0.0

    sub, empty = smart_tight_crop(raw_crop, is_number=False, allow_empty=False)
    if empty or sub is None or sub.size == 0:
        return None, 0.0, 0.0
    g = cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY).astype(np.float32)
    border = np.concatenate([g[0, :], g[-1, :], g[:, 0], g[:, -1]])
    bg = float(np.median(border))
    fg = np.clip(g - bg, 0.0, 255.0)
    if float(fg.max()) < 20.0:
        fg = np.clip(bg - g, 0.0, 255.0)
    mx = float(fg.max())
    if mx < 18.0:
        return None, 0.0, 0.0
    fg = fg / mx
    ys, xs = np.where(fg > 0.30)
    if len(xs) < 6 or len(ys) < 6:
        return None, 0.0, 0.0
    obs = fg[int(ys.min()):int(ys.max()) + 1, int(xs.min()):int(xs.max()) + 1]
    oh, ow = obs.shape
    oa = ow / max(1.0, float(oh))
    H_STD = 32
    W_STD = max(12, min(260, int(round(H_STD * oa))))
    o_res = cv2.resize(obs, (W_STD, H_STD), interpolation=cv2.INTER_CUBIC)
    o_pad = cv2.copyMakeBorder(o_res, 2, 2, 3, 3, cv2.BORDER_CONSTANT, value=0.0)

    lang_idx = {'en': 0, 'zh': 1, 'ja': 2}.get(lang, 1)
    scored: list[tuple[float, str]] = []
    for cand in candidates:
        row = name_map.get(cand)
        if not row:
            continue
        label = (row[lang_idx] if lang_idx < len(row) and row[lang_idx] else row[0]).strip()
        if not label:
            continue
        # Fast aspect pre-filter when scanning larger legal move sets (>6 candidates)
        if len(candidates) > 6 and lang in ('zh', 'ja'):
            est_chars = oa
            if abs(len(label) - est_chars) > max(1.4, 0.45 * est_chars):
                continue
        ck = (lang, label)
        tpl = _VISUAL_TPL_CACHE.get(ck)
        if tpl is None:
            im = Image.new('L', (720, 110), 0)
            ImageDraw.Draw(im).text((20, 15), label, fill=255, font=font)
            arr = np.asarray(im, dtype=np.float32) / 255.0
            tys, txs = np.where(arr > 0.15)
            if len(txs) < 4 or len(tys) < 4:
                continue
            tpl = arr[int(tys.min()):int(tys.max()) + 1, int(txs.min()):int(txs.max()) + 1]
            _VISUAL_TPL_CACHE[ck] = tpl
        th, tw = tpl.shape
        ta = tw / max(1.0, float(th))
        asp = min(oa, ta) / max(oa, ta)
        if asp < 0.55:
            scored.append((0.0, cand))
            continue
        t_res = cv2.resize(tpl, (W_STD, H_STD), interpolation=cv2.INTER_AREA)
        t_res = cv2.GaussianBlur(t_res, (3, 3), 0.9)
        ncc = float(cv2.matchTemplate(o_pad, t_res, cv2.TM_CCOEFF_NORMED).max())
        scored.append((asp * max(0.0, ncc), cand))

    if not scored:
        return None, 0.0, 0.0
    scored.sort(key=lambda x: -x[0])
    best_sc, best_can = scored[0]
    second_sc = scored[1][0] if len(scored) > 1 else 0.0
    margin = best_sc - second_sc
    if best_sc >= min_score and (len(scored) == 1 or margin >= min_margin):
        return best_can, best_sc, margin
    return None, best_sc, margin


def _is_unique_cjk2_match(
    raw_cands_with_conf: list[tuple[str, float]],
    chosen: str | None,
    allowed,
    idx_map: dict[str, list[tuple[str, str]]],
    *,
    min_ocr_conf: float = 0.45,
) -> bool:
    """Return True when a 2-char Chinese OCR reading with a 1-char glyph slip uniquely identifies `chosen`
    inside the already-locked species' legal move/ability set (no runner-up >= 0.45)."""
    if not chosen or not raw_cands_with_conf:
        return False
    chosen_cjk2 = [cn for cn, _ in idx_map.get(chosen, ()) if _is_cjk2(cn)]
    if not chosen_cjk2:
        return False
    for raw_txt, ocr_conf in raw_cands_with_conf:
        if float(ocr_conf or 0.0) < min_ocr_conf:
            continue
        nr = norm(clean_ocr_noise(raw_txt))
        if not _is_cjk2(nr):
            continue
        if not any((nr[0] == cn[0]) ^ (nr[1] == cn[1]) for cn in chosen_cjk2):
            continue
        sk = jp_skeleton(raw_txt)
        runner_up = 0.0
        for cand in allowed:
            if cand == chosen:
                continue
            c_sc = max((field_similarity(nr, sk, cn, cs) for cn, cs in idx_map.get(cand, ())), default=0.0)
            if c_sc > runner_up:
                runner_up = c_sc
                if runner_up >= 0.45:
                    break
        if runner_up < 0.45:
            return True
    return False


def field_similarity(raw_norm: str, raw_skel: str, cand_norm: str, cand_skel: str) -> float:
    if not raw_norm or not cand_norm:
        return 0.0
    if raw_norm == cand_norm:
        return 1.0
    r_exact = SequenceMatcher(None, raw_norm, cand_norm).ratio()
    if raw_skel and cand_skel:
        if raw_skel == cand_skel:
            return max(0.94, 0.30 * r_exact + 0.70)
        r_skel = SequenceMatcher(None, raw_skel, cand_skel).ratio()
        if len(raw_skel) == len(cand_skel) + 1 and raw_skel.startswith(cand_skel):
            r_skel = max(r_skel, 0.93)
        elif len(raw_skel) == len(cand_skel) + 2 and raw_skel.startswith(cand_skel) and len(cand_skel) >= 4:
            r_skel = max(r_skel, 0.88)
        return 0.42 * r_exact + 0.58 * r_skel
    return r_exact


def calc_stat(base: int, sp: int, is_hp: bool, mult: float) -> int:
    if is_hp:
        return 1 if base == 1 else ((2 * base + 31) * 50) // 100 + 60 + sp
    return int((((2 * base + 31) * 50) // 100 + 5 + sp) * mult)


def _looks_like_image(raw: bytes) -> bool:
    if raw.startswith(b'\xff\xd8\xff'):  # JPEG
        return True
    if raw.startswith(b'\x89PNG\r\n\x1a\n'):  # PNG
        return True
    if raw[:4] == b'RIFF' and raw[8:12] == b'WEBP':  # WebP
        return True
    if raw.startswith((b'BM', b'GIF87a', b'GIF89a')):
        return True
    return False


def decode_image_bytes(raw: bytes):
    """Strictly validate byte length, image header, dimensions, and decode image bytes in memory."""
    if not isinstance(raw, (bytes, bytearray)) or not (64 <= len(raw) <= MAX_IMAGE_BYTES) or not _looks_like_image(bytes(raw[:16])):
        raise TeamOcrError('invalid_image')
    try:
        import cv2
        import numpy as np
    except ImportError as exc:
        raise TeamOcrError('not_configured') from exc
    # Pre-check image header dimensions with Pillow when available to guard decompression bombs.
    try:
        import io
        from PIL import Image
        Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        with Image.open(io.BytesIO(raw)) as im:
            w, h = im.size
            if w <= 0 or h <= 0 or w > MAX_IMAGE_DIM or h > MAX_IMAGE_DIM or w * h > MAX_IMAGE_PIXELS:
                raise TeamOcrError('invalid_image')
    except TeamOcrError:
        raise
    except ImportError:
        pass
    except Exception as exc:
        raise TeamOcrError('invalid_image') from exc
    arr = np.frombuffer(raw, dtype=np.uint8)
    frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if frame is None or frame.ndim != 3:
        raise TeamOcrError('invalid_image')
    h, w = frame.shape[:2]
    if w > MAX_IMAGE_DIM or h > MAX_IMAGE_DIM or w * h > MAX_IMAGE_PIXELS:
        raise TeamOcrError('invalid_image')
    return frame


def decode_base64_image(payload: str) -> bytes:
    if not isinstance(payload, str) or not payload.strip():
        raise TeamOcrError('invalid_image')
    s = payload.strip()
    if s.startswith('data:'):
        if ',' not in s:
            raise TeamOcrError('invalid_image')
        s = s.split(',', 1)[1]
    if len(s) > int(MAX_IMAGE_BYTES * 1.4):
        raise TeamOcrError('invalid_image')
    try:
        return base64.b64decode(s, validate=True)
    except Exception as exc:
        raise TeamOcrError('invalid_image') from exc


def _order_quad(pts):
    import numpy as np
    pts = np.asarray(pts, dtype=np.float32).reshape(4, 2)
    s = pts.sum(axis=1)
    d = np.diff(pts, axis=1).reshape(-1)
    return np.array([pts[np.argmin(s)], pts[np.argmin(d)], pts[np.argmax(s)], pts[np.argmax(d)]], dtype=np.float32)


def detect_and_rectify(frame) -> tuple[Any | None, dict]:
    import cv2
    import numpy as np
    h, w = frame.shape[:2]
    if h < 200 or w < 300:
        return None, {'reason': 'image_too_small'}
    scale = 1.0
    work = frame
    if max(h, w) > 1600:
        scale = 1600.0 / max(h, w)
        work = cv2.resize(frame, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    wh, ww = work.shape[:2]
    hsv = cv2.cvtColor(work, cv2.COLOR_BGR2HSV)

    def card_masks():
        purple = cv2.inRange(hsv, (102, 32, 60), (168, 225, 250))
        yield purple
        # A slight blue cast can join adjacent cards through their lavender
        # shadows. Separate the saturated interiors before widening for dim shots.
        sample = purple[::8, ::8]
        if cv2.countNonZero(sample) >= sample.size * 0.04:
            saturation = hsv[::8, ::8, 1][sample != 0]
            floor = int(np.median(saturation) * 0.55)
            if floor > 32:
                yield cv2.inRange(hsv, (102, floor, 60), (168, 225, 250))
        yield cv2.inRange(hsv, (94, 20, 45), (175, 245, 255))
        yield cv2.inRange(hsv, (88, 14, 38), (179, 255, 255))

    dst_pts = np.vstack([
        np.array([[ox, oy], [ox + CARD_W, oy], [ox + CARD_W, oy + CARD_H], [ox, oy + CARD_H]], dtype=np.float32)
        for ox, oy in CARD_ORIGINS
    ])
    failure = 'grid_not_found'
    for mask in card_masks():
        k_h = max(3, round(wh / 160))
        k_w = max(5, round(ww / 140))
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((k_h, k_w), np.uint8))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((max(3, k_h), max(5, k_w)), np.uint8))
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        cands = []
        for c in contours:
            area = cv2.contourArea(c)
            if area < (ww * wh) * 0.007:
                continue
            rect = cv2.minAreaRect(c)
            (cx, cy), (rw, rh), _ = rect
            long_s, short_s = max(rw, rh), min(rw, rh)
            if short_s < 12:
                continue
            ratio = long_s / short_s
            if not (2.4 < ratio < 5.2):
                continue
            if not (0.11 * ww < long_s < 0.54 * ww and 0.05 * wh < short_s < 0.36 * wh):
                continue
            if area / (long_s * short_s) < 0.70:
                continue
            box = _order_quad(cv2.boxPoints(rect))
            vec = box[1] - box[0]
            ang = float(np.degrees(np.arctan2(vec[1], vec[0])))
            if abs(ang) > 25.0:
                continue
            cands.append((box, cx, cy, long_s, short_s, ang, area))
        if len(cands) < 6:
            continue
        if len(cands) > 6:
            best_group = None
            for ref in cands:
                group = [
                    x for x in cands
                    if abs(x[3] - ref[3]) <= 0.24 * ref[3]
                    and abs(x[4] - ref[4]) <= 0.26 * ref[4]
                    and abs(x[5] - ref[5]) <= 9.0
                ]
                if len(group) == 6:
                    best_group = group
                    break
            if not best_group:
                continue
            cands = best_group
        med_w = float(np.median([c[3] for c in cands]))
        med_h = float(np.median([c[4] for c in cands]))
        med_ang = float(np.median([c[5] for c in cands]))
        if any(abs(c[3] - med_w) > 0.24 * med_w or abs(c[4] - med_h) > 0.26 * med_h or abs(c[5] - med_ang) > 9.0 for c in cands):
            continue
        rad = np.radians(-med_ang)
        cos_a, sin_a = np.cos(rad), np.sin(rad)
        proj = [(c[1] * cos_a - c[2] * sin_a, c[1] * sin_a + c[2] * cos_a, c) for c in cands]
        proj.sort(key=lambda t: t[0])
        left = sorted(proj[:3], key=lambda t: t[1])
        right = sorted(proj[3:], key=lambda t: t[1])
        if any(abs(a[1] - b[1]) > med_h * 0.40 for a, b in zip(left, right)):
            continue
        if any(not (0.82 * med_h <= col[i + 1][1] - col[i][1] <= 1.72 * med_h) for col in (left, right) for i in range(2)):
            continue
        if min(b[0] - a[0] for a, b in zip(left, right)) < 0.82 * med_w:
            continue
        ordered = [t[2][0] / scale for pair in zip(left, right) for t in pair]
        src_pts = np.vstack(ordered).astype(np.float32)
        H, inliers = cv2.findHomography(src_pts, dst_pts, method=cv2.RANSAC, ransacReprojThreshold=10.0)
        # A shadow merged into one column can skew the entire opposite column.
        # Retry segmentation if more than a card's worth of corners disagree.
        if H is None or int(inliers.sum()) < 20:
            failure = 'homography_failed'
            continue
        warped = cv2.warpPerspective(frame, H, (CANON_W, CANON_H), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        return warped, {'angle_deg': round(med_ang, 2)}
    return None, {'reason': failure}


def detect_tab(warped) -> str | None:
    import cv2
    import numpy as np
    # The HP heart and first move icon occupy different positions. Local
    # contrast survives white balance changes and a cropped or obscured tab.
    stats_votes = ability_votes = 0
    for x, y in CARD_ORIGINS:
        heart = cv2.cvtColor(warped[y+44:y+68, x+28:x+56], cv2.COLOR_BGR2GRAY)
        move = cv2.cvtColor(warped[y+8:y+36, x+366:x+398], cv2.COLOR_BGR2GRAY)
        hp_contrast, move_contrast = heart.std(), move.std()
        if hp_contrast > 28 and move_contrast < 18:
            stats_votes += 1
        elif hp_contrast < 16 and move_contrast > 18:
            ability_votes += 1
    if stats_votes >= 5:
        return 'stats'
    if ability_votes >= 5:
        return 'ability'
    band = warped[10:84, 240:1080]
    hsv = cv2.cvtColor(band, cv2.COLOR_BGR2HSV)
    green = cv2.inRange(hsv, (20, 70, 95), (68, 255, 255))
    # The lit tab is the largest yellow-green blob; yellow wallpaper beside the L/R buttons is a
    # separate, smaller blob and must not pull the position toward the middle.
    n, _, stats, centroids = cv2.connectedComponentsWithStats(green, connectivity=8)
    if n <= 1:
        return None
    idx = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    if int(stats[idx, cv2.CC_STAT_AREA]) < 100:
        return None
    rel_x = float(centroids[idx][0]) / band.shape[1]
    if 0.42 <= rel_x <= 0.58:
        return None
    return 'ability' if rel_x < 0.5 else 'stats'


def _different_teams(ability, stats) -> bool:
    """Reject clear slot conflicts without requiring identical colours or names."""
    import cv2

    conflicts = 0
    for x, y in CARD_ORIGINS:
        # Sprites and names are shared. Allow small independent rectification
        # errors and require disagreement in both regions on multiple cards.
        for left, right in ((9, 60), (67, 228)):
            ref = cv2.cvtColor(ability[y+4:y+35, x+left:x+right], cv2.COLOR_BGR2GRAY)
            area = cv2.cvtColor(stats[y-7:y+46, x+left-9:x+right+9], cv2.COLOR_BGR2GRAY)
            if cv2.matchTemplate(area, ref, cv2.TM_CCOEFF_NORMED).max() >= 0.65:
                break
        else:
            conflicts += 1
    return conflicts >= 2


def smart_tight_crop(crop, *, is_number: bool = False, allow_empty: bool = True):
    import cv2
    import numpy as np
    if crop.size == 0:
        return crop, True
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY).astype(np.float32)
    bg_map = cv2.GaussianBlur(gray, (0, 0), sigmaX=15, sigmaY=9)
    diff = gray - bg_map
    peak = float(np.percentile(diff, 99.3))
    if peak < (14.0 if allow_empty else 8.0):
        return (crop, True) if allow_empty else (crop, False)
    thresh = max(8.0, peak * (0.40 if is_number else 0.34))
    mask = diff > thresh
    cols = np.where(mask.sum(axis=0) >= 2)[0]
    rows = np.where(mask.sum(axis=1) >= 2)[0]
    if len(cols) < (2 if is_number else 3) or len(rows) < 3:
        return (crop, True) if allow_empty else (crop, False)
    if not is_number and len(cols) > 6:
        gaps = np.where(np.diff(cols) > 42)[0]
        if len(gaps):
            c_end = cols[gaps[0]]
            if c_end - cols[0] >= 18:
                cols = cols[:gaps[0] + 1]
    h, w = crop.shape[:2]
    pad_x = 6 if is_number else 8
    x0, x1 = max(0, int(cols[0]) - pad_x), min(w, int(cols[-1]) + pad_x + 2)
    y0, y1 = max(0, int(rows[0]) - 4), min(h, int(rows[-1]) + 5)
    sub = crop[y0:y1, x0:x1]
    sub_g = cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY)
    if float(np.percentile(sub_g, 99) - np.percentile(sub_g, 20)) < 95:
        lab = cv2.cvtColor(sub, cv2.COLOR_BGR2LAB)
        l, a, b = cv2.split(lab)
        l = cv2.normalize(l, None, 0, 255, cv2.NORM_MINMAX)
        sub = cv2.cvtColor(cv2.merge([l, a, b]), cv2.COLOR_LAB2BGR)
    return sub, False


def _move_ink(crop):
    """Remove the icon edge, horizontal stripes and faint card number."""
    import cv2
    import numpy as np
    gray = cv2.cvtColor(crop[:, 7:], cv2.COLOR_BGR2GRAY)
    contrast = gray.astype(np.float32) - np.median(gray, axis=1, keepdims=True)
    peak = float(np.percentile(contrast, 99.4))
    if peak < 30:
        return None
    mask = (contrast > max(25, peak * 0.50)).astype(np.uint8)
    x, y, w, h = cv2.boundingRect(mask)
    if w < 12 or h < 8:
        return None
    ink = np.where(contrast[y:y+h, x:x+w] > max(25, peak * 0.60), 0, 255).astype(np.uint8)
    padded = cv2.copyMakeBorder(ink, 8, 8, 8, 8, cv2.BORDER_CONSTANT, value=255)
    return cv2.cvtColor(padded, cv2.COLOR_GRAY2BGR)


def enhance_for_reread(crop):
    import cv2
    up = cv2.resize(crop, (0, 0), fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
    lab = cv2.cvtColor(up, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=2.4, tileGridSize=(4, 4))
    l = clahe.apply(l)
    merged = cv2.cvtColor(cv2.merge([l, a, b]), cv2.COLOR_LAB2BGR)
    blur = cv2.GaussianBlur(merged, (0, 0), 1.0)
    return cv2.addWeighted(merged, 1.45, blur, -0.45, 0)


def has_item_icon(warped_ab, slot: int) -> bool:
    import cv2
    ox, oy = CARD_ORIGINS[slot]
    icon = warped_ab[int(oy + CARD_H * 0.50):int(oy + CARD_H * 0.78), int(ox + CARD_W * 0.025):int(ox + CARD_W * 0.095)]
    if icon.size == 0:
        return True
    hsv = cv2.cvtColor(icon, cv2.COLOR_BGR2HSV)
    non_purple = ((hsv[:, :, 0] < 95) | (hsv[:, :, 0] > 158)) & (hsv[:, :, 1] > 45) & (hsv[:, :, 2] > 60)
    gray = cv2.cvtColor(icon, cv2.COLOR_BGR2GRAY)
    edge_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    return int(non_purple.sum()) >= 20 or edge_var >= 180.0


def detect_nature_arrows(warped, slot: int) -> tuple[str | None, str | None]:
    import cv2
    ox, oy = CARD_ORIGINS[slot]
    plus_scores, minus_scores = {}, {}
    for stat, (a, b, c, d) in STAT_LABEL_BOXES.items():
        box = warped[int(oy + CARD_H * b):int(oy + CARD_H * d), int(ox + CARD_W * a):int(ox + CARD_W * c)]
        hsv = cv2.cvtColor(box, cv2.COLOR_BGR2HSV)
        red = cv2.inRange(hsv, (0, 55, 95), (19, 255, 255)) | cv2.inRange(hsv, (156, 55, 95), (180, 255, 255))
        cyan = cv2.inRange(hsv, (78, 65, 115), (107, 255, 255))
        plus_scores[stat] = int((red > 0).sum())
        minus_scores[stat] = int((cyan > 0).sum())
    best_p = max(plus_scores.items(), key=lambda kv: kv[1])
    best_m = max(minus_scores.items(), key=lambda kv: kv[1])
    plus = best_p[0] if best_p[1] >= 10 else None
    minus = best_m[0] if best_m[1] >= 10 else None
    if plus == minus:
        return None, None
    return plus, minus


def _gender_badge(region) -> str | None:
    """The ♀ / ♂ disc on a card's name bar: 'F', 'M', or None when the card shows none.

    The disc is whatever differs from the bar's own colour: the bar is lavender on a clean capture
    and plain blue on a white-balance-shifted one, so no fixed colour tells the bar from a ♂ disc.
    A red disc reads F and a blue one M; anything else reads as no badge rather than as a guess."""
    import cv2
    import numpy as np
    if region is None or region.size == 0:
        return None
    bar = np.median(region.reshape(-1, 3), axis=0).astype(np.int16)
    hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
    hue = hsv[:, :, 0]
    vivid = (np.abs(region.astype(np.int16) - bar).max(axis=2) > 48) & (hsv[:, :, 1] > 110) & (hsv[:, :, 2] > 80)
    area = {}
    for gender, mask in (('F', vivid & ((hue <= 12) | (hue >= 165))), ('M', vivid & (hue >= 95) & (hue <= 128))):
        n, _, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
        area[gender] = max((int(a) for _x, _y, w, h, a in stats[1:n] if 0.6 <= w / max(1, h) <= 1.6), default=0)
    need = max(40, int(0.045 * region.shape[0] * region.shape[1]))
    for gender, other in (('F', 'M'), ('M', 'F')):
        if area[gender] >= need and area[gender] > 2 * area[other]:
            return gender
    return None


def detect_visual_cues(warped_ab, slot: int) -> dict[str, Any]:
    import cv2
    ox, oy = CARD_ORIGINS[slot]
    # The gender badge has a fixed place on the name bar, left of the type icons.
    badge = warped_ab[int(oy + CARD_H * 0.02):int(oy + CARD_H * 0.25), int(ox + CARD_W * 0.395):int(ox + CARD_W * 0.478)]
    y0, y1 = max(0, oy - 12), min(warped_ab.shape[0], oy + 62)
    x0, x1 = max(0, ox - 6), min(warped_ab.shape[1], ox + 66)
    spr = warped_ab[y0:y1, x0:x1]
    hsv_spr = cv2.cvtColor(spr, cv2.COLOR_BGR2HSV)
    yellow_px = int(((hsv_spr[:, :, 0] >= 18) & (hsv_spr[:, :, 0] <= 38) & (hsv_spr[:, :, 1] >= 100) & (hsv_spr[:, :, 2] >= 120)).sum())
    blue_px = int(((hsv_spr[:, :, 0] >= 95) & (hsv_spr[:, :, 0] <= 125) & (hsv_spr[:, :, 1] >= 80) & (hsv_spr[:, :, 2] >= 100)).sum())
    return {'gender': _gender_badge(badge), 'spr_yellow': yellow_px, 'spr_blue': blue_px}


class DexIndex:
    def __init__(self, db_path: Path):
        if not db_path.is_file():
            raise TeamOcrError('not_configured', f'dex database not found: {db_path}')
        con = sqlite3.connect(f'{db_path.resolve().as_uri()}?mode=ro&immutable=1', uri=True)
        con.execute('pragma query_only = on')
        try:
            self.pokemon: list[dict[str, Any]] = []
            self.by_canonical: dict[str, dict[str, Any]] = {}
            self.mega_item_to_base: dict[str, set[str]] = {}
            for row in con.execute(
                'SELECT canonical, display_name, display_name_ja, stats_json, abilities_json, is_mega, base_species, types_json, required_item FROM pokemon'
            ):
                r = json.loads(row[3])
                st = {'hp': r['hp'], 'atk': r['at'], 'def': r['df'], 'spa': r['sa'], 'spd': r['sd'], 'spe': r['sp']}
                entry = {
                    'canonical': row[0], 'zh': row[1] or '', 'ja': row[2] or '',
                    'stats': st, 'abilities': json.loads(row[4]), 'is_mega': bool(row[5]),
                    'base_species': row[6] or row[0], 'types': json.loads(row[7] or '[]'),
                    'required_item': row[8] or '',
                }
                self.by_canonical[row[0]] = entry
                if entry['required_item']:
                    self.mega_item_to_base.setdefault(entry['required_item'], set()).add(entry['base_species'])
                    self.mega_item_to_base[entry['required_item']].add(entry['canonical'])
                if not entry['is_mega']:
                    self.pokemon.append(entry)
            self.learnsets: dict[str, set[str]] = {}
            for p, m in con.execute('SELECT pokemon, move FROM learnsets'):
                self.learnsets.setdefault(p, set()).add(m)
            self.move_names = {r[0]: [r[0], r[1] or '', r[2] or ''] for r in con.execute('SELECT canonical, display_name, display_name_ja FROM moves')}
            self.ability_names = {r[0]: [r[0], r[1] or '', r[2] or ''] for r in con.execute('SELECT canonical, display_name, display_name_ja FROM abilities')}
            self.item_names = {r[0]: [r[0], r[1] or '', r[2] or ''] for r in con.execute('SELECT canonical, display_name, display_name_ja FROM items')}
            for alias, kind, canonical in con.execute('SELECT alias, kind, canonical FROM aliases'):
                if kind == 'move' and canonical in self.move_names:
                    self.move_names[canonical].append(alias)
                elif kind == 'ability' and canonical in self.ability_names:
                    self.ability_names[canonical].append(alias)
                elif kind == 'item' and canonical in self.item_names:
                    self.item_names[canonical].append(alias)
                elif kind == 'pokemon' and canonical in self.by_canonical:
                    self.by_canonical[canonical].setdefault('aliases', []).append(alias)
        finally:
            con.close()

        def build_pairs(src: dict[str, list[str]]) -> dict[str, list[tuple[str, str]]]:
            out = {}
            for k, vals in src.items():
                seen = set()
                pairs = []
                for v in vals:
                    nv = norm(v)
                    if nv and nv not in seen:
                        seen.add(nv)
                        pairs.append((nv, jp_skeleton(v)))
                out[k] = pairs
            return out

        self.move_idx = build_pairs(self.move_names)
        self.ability_idx = build_pairs(self.ability_names)
        self.item_idx = build_pairs(self.item_names)
        self.lettered_mega_groups: dict[str, list[str]] = {}
        for item in self.item_names:
            m = re.match(r'^(.+?)\s+([XYZ])$', item)
            if m:
                base = m.group(1)
                self.lettered_mega_groups.setdefault(base, []).append(item)
                if base in self.item_names and base not in self.lettered_mega_groups[base]:
                    self.lettered_mega_groups[base].append(base)
        # Derive gender-dimorphic male base species directly from the dex (every `X-F` form's base)
        self.male_dimorphic_bases: set[str] = {
            p['base_species'] for p in self.pokemon if p['canonical'].endswith('-F') and p['base_species']
        }
        for p in self.pokemon:
            labels = [p['canonical'], p['zh'], p['ja'], *(p.get('aliases') or [])]
            seen = set()
            pairs = []
            for v in labels:
                nv = norm(v)
                if nv and nv not in seen:
                    seen.add(nv)
                    pairs.append((nv, jp_skeleton(v)))
            p['label_idx'] = pairs

    def localized_label(self, names_map: dict[str, list[str]], canonical: str, lang: str) -> str:
        vals = names_map.get(canonical, [canonical, '', ''])
        loc = vals[1] if lang == 'zh' else vals[2] if lang == 'ja' else ''
        return f'{canonical} ({loc})' if loc and loc != canonical else canonical


def best_match(raw: str, candidates, idx_map: dict[str, list[tuple[str, str]]]) -> tuple[float, str | None]:
    cleaned = clean_ocr_noise(raw)
    nr, sk = norm(cleaned), jp_skeleton(cleaned)
    if not nr:
        return 0.0, None
    best_sc, best_c = 0.0, None
    for c in candidates:
        for cn, cs in idx_map.get(c, ()):
            sc = field_similarity(nr, sk, cn, cs)
            if sc > best_sc:
                best_sc, best_c = sc, c
                if best_sc >= 1.0:
                    return 1.0, c
    return best_sc, best_c


def _stats_confirmed(hits: int, math_ok: bool, spread: dict[str, Any]) -> bool:
    """Whether a slot's nature and spread are confirmed rather than merely solved.

    Six (stat value, SP) pairs that agree confirm themselves. With five, the sixth SP digit was
    unreadable (the slot-number watermark and stream overlays sit behind it), but it can still be
    pinned twice over: its stat value has a single SP solution, and that SP is exactly what the
    66-point budget leaves after the five confirmed ones. Two independent derivations agreeing is
    the same evidence as a second reading."""
    if hits == 6:
        return True
    return hits == 5 and math_ok and sum(int(spread[k]) for k in STATS) == 66


def _verify_model_sha256(path: Path, expected: str) -> None:
    if not path.is_file():
        raise TeamOcrError('not_configured', f'missing OCR model: {path.name}')
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    if h.hexdigest() != expected:
        raise TeamOcrError('not_configured', f'OCR model digest mismatch: {path.name}')


def _read_split_env(env_hint: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    is_wsl = os.name == 'posix' and (
        bool(os.environ.get('WSL_DISTRO_NAME') or os.environ.get('WSL_INTEROP'))
        or (Path('/proc/version').is_file() and 'microsoft' in Path('/proc/version').read_text(encoding='utf-8', errors='ignore').lower())
    )
    names = ('pc.env', 'config.env', 'secrets.env')
    if is_wsl and not any((env_hint / n).is_file() for n in (*names, 'secrets.enc')):
        users_root = Path('/mnt/c/Users')
        if users_root.is_dir():
            for entry in sorted(users_root.iterdir()):
                if entry.name in ('All Users', 'Default', 'Default User', 'Public') or not entry.is_dir():
                    continue
                cand = entry / '.pokemon-champions'
                if any((cand / n).is_file() for n in ('config.env', 'secrets.enc', 'pc.env')):
                    env_hint = cand
                    break
    if env_hint.is_dir():
        files = [env_hint / n for n in names]
        enc_path = env_hint / 'secrets.enc'
    elif env_hint.name in (*names, 'secrets.enc'):
        files = [env_hint.parent / n for n in names]
        enc_path = env_hint.parent / 'secrets.enc'
    else:
        files = [env_hint]
        enc_path = None
    for p in files:
        if p.is_file():
            try:
                for line in p.read_text(encoding='utf-8-sig', errors='ignore').splitlines():
                    s = line.strip()
                    if s and not s.startswith(('#', ';')) and '=' in s:
                        k, v = s.split('=', 1)
                        out[k.strip()] = v.strip().strip('"').strip("'")
            except OSError:
                pass
    if enc_path and enc_path.is_file():
        try:
            plain = ''
            for raw in enc_path.read_text(encoding='utf-8-sig').splitlines():
                line = raw.strip()
                if line.startswith('QD_SECRETS_DPAPI_V1:'):
                    b64 = line.split(':', 1)[1].strip()
                    if os.name == 'nt':
                        import ctypes
                        from ctypes import wintypes
                        class _BLOB(ctypes.Structure):
                            _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_char))]
                        raw_bytes = base64.b64decode(b64)
                        ent = b'QuarkDrive.pc_env.v1'
                        in_buf = ctypes.create_string_buffer(raw_bytes, len(raw_bytes))
                        ent_buf = ctypes.create_string_buffer(ent, len(ent))
                        in_b = _BLOB(len(raw_bytes), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
                        ent_b = _BLOB(len(ent), ctypes.cast(ent_buf, ctypes.POINTER(ctypes.c_char)))
                        out_b = _BLOB()
                        if ctypes.windll.crypt32.CryptUnprotectData(
                            ctypes.byref(in_b), None, ctypes.byref(ent_b), None, None, 0x1, ctypes.byref(out_b)
                        ):
                            try:
                                plain = ctypes.string_at(out_b.pbData, out_b.cbData).decode('utf-8-sig')
                            finally:
                                ctypes.windll.kernel32.LocalFree(out_b.pbData)
                    elif is_wsl:
                        import subprocess
                        ps = '/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe'
                        if Path(ps).is_file():
                            proc = subprocess.run(
                                [ps, '-NoProfile', '-NonInteractive', '-Command',
                                 "Add-Type -AssemblyName System.Security; "
                                 "$r=[Convert]::FromBase64String(([Console]::In.ReadToEnd()).Trim()); "
                                 "$e=[Text.Encoding]::UTF8.GetBytes('QuarkDrive.pc_env.v1'); "
                                 "$o=[Security.Cryptography.ProtectedData]::Unprotect($r,$e,[Security.Cryptography.DataProtectionScope]::LocalMachine); "
                                 "[Console]::Out.Write([Convert]::ToBase64String($o))"],
                                input=b64, capture_output=True, text=True, timeout=30,
                            )
                            if proc.returncode == 0 and proc.stdout.strip():
                                plain = base64.b64decode(proc.stdout.strip()).decode('utf-8-sig')
                    break
                if line.startswith('QD_SECRETS_KEYFILE_V1:'):
                    import hmac
                    raw_bytes = base64.b64decode(line.split(':', 1)[1].strip())
                    if len(raw_bytes) >= 48:
                        kp = Path(os.environ.get('QD_SECRETS_KEYFILE') or (Path.home() / '.config/quark-drive/.secrets.key'))
                        key = base64.b64decode(kp.read_text(encoding='ascii').strip())
                        nonce, mac, ct = raw_bytes[:16], raw_bytes[16:48], raw_bytes[48:]
                        if hmac.compare_digest(mac, hmac.new(key, b'mac|' + nonce + ct, hashlib.sha256).digest()):
                            ek = hmac.new(key, b'enc|' + nonce, hashlib.sha256).digest()
                            buf = bytearray(len(ct))
                            off = ctr = 0
                            while off < len(ct):
                                blk = hashlib.sha256(ek + ctr.to_bytes(8, 'big')).digest()
                                ch = ct[off:off + len(blk)]
                                for i, b in enumerate(ch):
                                    buf[off + i] = b ^ blk[i]
                                off += len(ch); ctr += 1
                            plain = bytes(buf).decode('utf-8-sig')
                    break
            for pl in plain.splitlines():
                s = pl.strip()
                if s and not s.startswith(('#', ';')) and '=' in s:
                    k, v = s.split('=', 1)
                    out[k.strip()] = v.strip().strip('"').strip("'")
        except Exception:
            pass
    return out


def _read_vlm_config() -> dict[str, str] | None:
    """Discover optional OpenCode Go VLM credentials from environment or ~/.pokemon-champions/{config.env,secrets.enc}."""
    if os.environ.get('QD_TEAM_OCR_VLM_DISABLE', '').strip().lower() in ('1', 'true', 'yes'):
        return None
    api_key = os.environ.get('QD_TEAM_OCR_VLM_API_KEY', '').strip() or os.environ.get('PCUI_OC_API_KEY', '').strip()
    base_url = os.environ.get('QD_TEAM_OCR_VLM_BASE_URL', '').strip() or os.environ.get('PCUI_OC_BASE_URL', '').strip() or OPENCODE_BASE_URL
    model = os.environ.get('QD_TEAM_OCR_VLM_MODEL', '').strip() or os.environ.get('PCUI_OC_MODEL', '').strip() or OPENCODE_MODEL
    if not api_key:
        env_path = Path(os.environ.get('QD_PC_ENV', str(Path.home() / '.pokemon-champions'))).expanduser()
        loaded = _read_split_env(env_path)
        api_key = loaded.get('QD_TEAM_OCR_VLM_API_KEY', '') or loaded.get('PCUI_OC_API_KEY', '')
        base_url = loaded.get('QD_TEAM_OCR_VLM_BASE_URL', '') or loaded.get('PCUI_OC_BASE_URL', '') or base_url
        model = loaded.get('QD_TEAM_OCR_VLM_MODEL', '') or loaded.get('PCUI_OC_MODEL', '') or model
    if not api_key:
        return None
    return {'api_key': api_key, 'base_url': base_url.rstrip('/'), 'model': model}


_ORT_INIT_LOCK = threading.Lock()


class TeamImageOCR:
    """Thread-safe, lazily-initialized dual-screenshot OCR engine."""

    def __init__(
        self,
        model_dir: Path | None = None,
        dex_db: Path | None = None,
        *,
        threads: int = 2,
        vlm_config: dict[str, str] | None = None,
        enable_vlm_fallback: bool = True,
        vlm_score_threshold: float = 0.62,
        vlm_timeout: float = 75.0,
        shared_rec_getter: Callable[[str], Any | None] | None = None,
    ):
        try:
            import cv2  # type: ignore[import-not-found]
            cv2.setNumThreads(1)
        except Exception:
            pass
        self.model_dir = model_dir if model_dir is not None else default_model_dir()
        self.dex_db = dex_db if dex_db is not None else default_dex_db()
        self.threads = max(1, min(2, int(threads)))
        self.enable_vlm_fallback = enable_vlm_fallback
        self._vlm_config = vlm_config
        self.vlm_score_threshold = vlm_score_threshold
        self.vlm_timeout = vlm_timeout
        self._shared_rec_getter = shared_rec_getter
        self._lock = threading.Lock()
        self._dex: DexIndex | None = None
        self._engines: dict[str, Any] = {}
        self._v6_failed = False

    def is_available(self) -> bool:
        if self.model_dir is None or not self.model_dir.is_dir() or not self.dex_db.is_file():
            return False
        return ocr_generation(self.model_dir) is not None and _has_module('cv2')

    def _get_dex(self) -> DexIndex:
        if self._dex is None:
            with self._lock:
                if self._dex is None:
                    self._dex = DexIndex(self.dex_db)
        return self._dex

    def _get_rec(self, key: str):
        if key in self._engines:
            return self._engines[key]
        with self._lock:
            if key in self._engines:
                return self._engines[key]
            if self.model_dir is None:
                raise TeamOcrError('not_configured')
            generation = ocr_generation(self.model_dir)
            if generation is None:
                raise TeamOcrError('not_configured')
            if generation == 'v6' and not self._v6_failed:
                # One model reads every language: the per-language keys share a single engine.
                try:
                    if 'v6' not in self._engines:
                        model_path = self.model_dir / MODEL_FILE_V6[0]
                        _verify_model_sha256(model_path, MODEL_FILE_V6[1])   # also before a shared engine
                        shared_v6 = None
                        if self._shared_rec_getter is not None:
                            try:
                                shared_v6 = self._shared_rec_getter(key)
                            except Exception:
                                shared_v6 = None
                        # Shared only when it is the same one-model engine (a v4 engine is per language).
                        if getattr(shared_v6, 'ocr_generation', None) != 'v6' or not hasattr(shared_v6, 'text_recognizer'):
                            shared_v6 = RapidV3Rec(model_path, self.threads)
                        self._engines['v6'] = shared_v6
                    self._engines[key] = self._engines['v6']
                    return self._engines[key]
                except Exception as exc:
                    # A present package can still fail to import (a missing dependency) and a weight can
                    # be damaged: use the legacy engine when it can run instead of refusing every image.
                    if not _legacy_available(self.model_dir):
                        raise exc if isinstance(exc, TeamOcrError) else TeamOcrError('not_configured') from exc
                    self._v6_failed = True
                    logging.getLogger('team_image_ocr').warning(
                        'PP-OCRv6 engine unavailable (%s: %s); falling back to PP-OCRv4', type(exc).__name__, exc)
            fn, sha = MODEL_FILES[key]
            model_path = self.model_dir / fn
            _verify_model_sha256(model_path, sha)
            if self._shared_rec_getter is not None:
                try:
                    shared_eng = self._shared_rec_getter(key)
                    if shared_eng is not None and hasattr(shared_eng, 'text_recognizer') and getattr(shared_eng, 'ocr_generation', 'v4') == 'v4':
                        self._engines[key] = shared_eng
                        return shared_eng
                except Exception:
                    pass
            try:
                from rapidocr_onnxruntime import RapidOCR
                import rapidocr_onnxruntime.utils as utils
            except ImportError as exc:
                raise TeamOcrError('not_configured') from exc
            threads = self.threads
            with _ORT_INIT_LOCK:
                orig = utils.SessionOptions

                def opts():
                    v = orig()
                    v.log_severity_level = 3
                    v.intra_op_num_threads = threads
                    v.inter_op_num_threads = 1
                    return v

                utils.SessionOptions = opts
                try:
                    eng = RapidOCR(use_angle_cls=False, use_text_det=False, rec_model_path=str(model_path))
                finally:
                    utils.SessionOptions = orig
            self._engines[key] = eng
            return eng

    def _detect_lang(self, warped_stats) -> str:
        crops, keys = [], []
        for slot in (0, 1):
            ox, oy = CARD_ORIGINS[slot]
            for k in ('atk', 'def', 'spa', 'spd', 'spe'):
                a, b, _, d = STAT_LABEL_BOXES[k]
                raw = warped_stats[int(oy + CARD_H * b):int(oy + CARD_H * d), int(ox + CARD_W * a):int(ox + CARD_W * (a + 0.13))]
                sub, _ = smart_tight_crop(raw, allow_empty=False)
                crops.append(sub)
                keys.append(k)
        scores, seen = {}, {}
        for lang, key in (('zh', 'ch'), ('ja', 'ja'), ('en', 'en')):
            rec = self._get_rec(key)
            rows = seen.get(id(rec))
            if rows is None:
                rows, _ = rec.text_recognizer(crops)
                seen[id(rec)] = rows
            total = 0.0
            for k, (txt, _sc) in zip(keys, rows):
                nt = norm(txt)
                sk = jp_skeleton(txt) if lang == 'ja' else ''
                refs = STAT_LABEL_REFS[lang][k]
                total += max(field_similarity(nt, sk, norm(r), jp_skeleton(r) if lang == 'ja' else '') for r in refs)
            scores[lang] = total
        return max(scores, key=scores.get)

    def _refine_lettered_mega_stone(self, raw_crop, item_can: str | None, raw_txt: str, dex: DexIndex) -> str | None:
        if not item_can:
            return item_can
        base_item = re.sub(r'\s+[XYZ]$', '', item_can)
        group = dex.lettered_mega_groups.get(base_item)
        if not group:
            return item_can
        sub, empty = smart_tight_crop(raw_crop, is_number=False, allow_empty=False)
        if empty or sub.shape[1] < 24:
            return item_can
        tail = enhance_for_reread(sub[:, int(sub.shape[1] * 0.72):])
        rows, _ = self._get_rec('en').text_recognizer([tail])
        tail_txt = (rows[0][0] if rows else '').strip().upper()
        tail_clean = re.sub(r'[^A-Z2]', '', tail_txt)
        suffix = None
        if tail_clean:
            last = tail_clean[-1]
            if last in ('X', 'Y', 'Z'):
                suffix = last
            elif last == '2' and f'{base_item} Z' in group:
                suffix = 'Z'
        if suffix and f'{base_item} {suffix}' in group:
            return f'{base_item} {suffix}'
        if re.search(r'[zZ2ス乙]$', clean_ocr_noise(raw_txt)) and f'{base_item} Z' in group:
            return f'{base_item} Z'
        return item_can

    def _vlm_refine(
        self,
        warped_ab,
        members: list[dict[str, Any]],
        debug_slots: list[dict[str, Any]],
        lang: str,
        dex: DexIndex,
    ) -> tuple[bool, int]:
        """Harnessed crop-level VLM refinement for flagged low-confidence fields only."""
        cfg = self._vlm_config if self._vlm_config is not None else _read_vlm_config()
        if not cfg:
            return False, 0

        import cv2
        import numpy as np

        tasks: list[dict[str, Any]] = []
        strips: list[tuple[str, Any]] = []
        thr = self.vlm_score_threshold
        for slot, (m, dbg) in enumerate(zip(members, debug_slots)):
            species = m.get('species')
            if not species or species not in dex.by_canonical:
                continue
            ox, oy = CARD_ORIGINS[slot]
            if m.get('item') and dbg['it_sc'] < thr:
                raw = warped_ab[int(oy + CARD_H * 0.50):int(oy + CARD_H * 0.78), int(ox + CARD_W * 0.02):int(ox + CARD_W * 0.56)]
                cands = sorted(dex.item_names.keys())
                tasks.append({
                    'id': f'S{slot+1}_ITEM', 'slot': slot, 'field': 'item', 'species': species,
                    'ocr_hint': dbg['raw_item'], 'candidates': cands,
                    'choices': [dex.localized_label(dex.item_names, c, lang) for c in cands],
                })
                strips.append((f'S{slot+1}_ITEM', raw))
            if dbg['ab_sc'] < thr:
                p_ab = dex.by_canonical[species]['abilities']
                if len(p_ab) > 1:
                    raw = warped_ab[int(oy + CARD_H * 0.26):int(oy + CARD_H * 0.52), int(ox + CARD_W * 0.08):int(ox + CARD_W * 0.56)]
                    tasks.append({
                        'id': f'S{slot+1}_ABIL', 'slot': slot, 'field': 'ability', 'species': species,
                        'ocr_hint': dbg['raw_ab'], 'candidates': p_ab,
                        'choices': [dex.localized_label(dex.ability_names, c, lang) for c in p_ab],
                    })
                    strips.append((f'S{slot+1}_ABIL', raw))
            p_moves = sorted(dex.learnsets.get(species, set()))
            mv_scs = dbg['mv_scs']
            for j in range(4):
                sc = mv_scs[j] if j < len(mv_scs) else 0.0
                if sc < thr:
                    _, b, _, d = ABILITY_BOXES[f'move{j}']
                    raw = warped_ab[int(oy + CARD_H * b):int(oy + CARD_H * d), int(ox + CARD_W * 0.58):int(ox + CARD_W * 0.98)]
                    tasks.append({
                        'id': f'S{slot+1}_M{j+1}', 'slot': slot, 'field': f'move{j}', 'species': species,
                        'ocr_hint': dbg['raw_moves'][j] if j < len(dbg['raw_moves']) else [],
                        'other_moves': [mv for k_i, mv in enumerate(m['moves']) if k_i != j],
                        'candidates': p_moves,
                        'choices': [dex.localized_label(dex.move_names, c, lang) for c in p_moves],
                    })
                    strips.append((f'S{slot+1}_M{j+1}', raw))

        if not tasks or len(tasks) > 16:
            return False, 0

        sheet_rows = []
        target_w = 880
        for label, crop in strips:
            up = cv2.resize(crop, (0, 0), fx=2.8, fy=2.8, interpolation=cv2.INTER_CUBIC)
            uh, uw = up.shape[:2]
            row = np.full((max(uh + 16, 110), target_w, 3), (36, 30, 44), dtype=np.uint8)
            cv2.putText(row, label, (14, 62), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (180, 255, 180), 2, cv2.LINE_AA)
            x_off = 175
            w_fit = min(uw, target_w - x_off - 12)
            row[8:8 + uh, x_off:x_off + w_fit] = up[:, :w_fit]
            sheet_rows.append(row)
        sheet = np.vstack(sheet_rows)
        ok, buf = cv2.imencode('.jpg', sheet, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        if not ok:
            return False, 0
        data_url = 'data:image/jpeg;base64,' + base64.b64encode(buf.tobytes()).decode('ascii')

        ptasks = []
        for t in tasks:
            entry = {'id': t['id'], 'field': t['field'], 'species': t['species'], 'ocr_hint': t['ocr_hint'], 'choices': t['choices']}
            if 'other_moves' in t:
                entry['other_moves'] = t['other_moves']
            ptasks.append(entry)

        prompt = (
            f"Verify {len(tasks)} cropped rows from an official Pokémon Champions summary screenshot (lang={lang}).\n"
            "Each row shows the left icon (colored type icon for moves, item sprite for items) and the name.\n"
            "For each id, pick the matching entry from `choices` and return ONLY its canonical English name (the part before parentheses).\n"
            "Do not duplicate moves already in `other_moves`. If a row is genuinely blank, return \"\".\n"
            "Return ONLY valid JSON: {\"answers\": {\"<id>\": \"<Canonical English>\"}}.\n\n"
            + json.dumps(ptasks, ensure_ascii=False)
        )
        payload = {
            'model': cfg['model'],
            'stream': False,
            'max_tokens': 6144,
            'thinking': {'type': 'enabled'},
            'reasoning_effort': 'high',
            'messages': [{
                'role': 'user',
                'content': [
                    {'type': 'text', 'text': prompt},
                    {'type': 'image_url', 'image_url': {'url': data_url}},
                ],
            }],
        }
        req = urllib.request.Request(
            f"{cfg['base_url']}/chat/completions",
            data=json.dumps(payload).encode('utf-8'),
            headers={
                'Authorization': f"Bearer {cfg['api_key']}",
                'Content-Type': 'application/json',
                'User-Agent': USER_AGENT,
                'x-opencode-session': f"qd-team-ocr-{int(time.time())}",
            },
            method='POST',
        )
        try:
            with urllib.request.urlopen(req, timeout=self.vlm_timeout) as resp:
                doc = json.loads(resp.read().decode('utf-8'))
            content = doc['choices'][0]['message'].get('content') or ''
            m_json = re.search(r'\{[\s\S]*\}', content)
            ans_map = json.loads(m_json.group(0)).get('answers', {}) if m_json else {}
            tokens = int((doc.get('usage') or {}).get('total_tokens') or 0)
        except Exception:
            return False, 0

        if not isinstance(ans_map, dict) or not ans_map:
            return False, tokens

        applied = False
        for t in tasks:
            raw_ans = ans_map.get(t['id'])
            if not isinstance(raw_ans, str):
                continue
            ans = raw_ans.split('(')[0].strip()
            if not ans or ans not in t['candidates']:
                continue
            slot = t['slot']
            sm = members[slot]
            dbg = debug_slots[slot]
            if t['field'] == 'item':
                sm['item'] = ans
                dbg['it_sc'] = 0.95
                applied = True
            elif t['field'] == 'ability':
                sm['ability'] = ans
                dbg['ab_sc'] = 0.95
                applied = True
            elif t['field'].startswith('move'):
                idx = int(t['field'][4:])
                # Update positional slot list cleanly without duplicates
                slot_moves = list(dbg['move_slots'])
                if ans not in slot_moves:
                    slot_moves[idx] = ans
                    dbg['move_slots'] = slot_moves
                    dbg['mv_scs'][idx] = 0.95
                    sm['moves'] = [mv for mv in slot_moves if mv]
                    applied = True
        return applied, tokens

    def recognize_frames(self, img_a, img_b, *, on_stage: Callable[[str], None] | None = None) -> dict[str, Any]:
        """Recognize an official Ability+Stats screenshot pair from two decoded BGR frames."""
        t0 = time.perf_counter()
        if on_stage:
            on_stage('rectify')
        w_a, _ = detect_and_rectify(img_a)
        w_b, _ = detect_and_rectify(img_b)
        if w_a is None or w_b is None:
            raise TeamOcrError('unsupported_layout')
        t_a, t_b = detect_tab(w_a), detect_tab(w_b)
        if t_a is None or t_b is None:
            raise TeamOcrError('unsupported_layout')
        if t_a == t_b:
            raise TeamOcrError('duplicate_tab')

        warped_ab, warped_st = (w_a, w_b) if t_a == 'ability' else (w_b, w_a)
        if _different_teams(warped_ab, warped_st):
            raise TeamOcrError('team_mismatch')
        dex = self._get_dex()
        if on_stage:
            on_stage('local_ocr')
        lang = self._detect_lang(warped_st)
        rec_key = {'ja': 'ja', 'zh': 'ch', 'en': 'en'}[lang]
        text_engine = self._get_rec(rec_key)
        en_engine = self._get_rec('en')

        # 1. Batch recognize 42 ability-tab text boxes
        ab_crops, ab_meta = [], []
        raw_ab_boxes = {}
        for slot, (ox, oy) in enumerate(CARD_ORIGINS):
            slot_has_item = has_item_icon(warped_ab, slot)
            for field, (a, b, c, d) in ABILITY_BOXES.items():
                raw_crop = warped_ab[int(oy + CARD_H * b):int(oy + CARD_H * d), int(ox + CARD_W * a):int(ox + CARD_W * c)]
                raw_ab_boxes[(slot, field)] = raw_crop
                allow_empty = (field == 'item' and not slot_has_item)
                sub, empty = smart_tight_crop(raw_crop, is_number=False, allow_empty=allow_empty)
                if not empty:
                    ab_crops.append(sub)
                    ab_meta.append((slot, field))
        ab_rows, _ = text_engine.text_recognizer(ab_crops) if ab_crops else ([], None)
        ab = [{f: ('', 0.0) for f in ABILITY_BOXES} for _ in range(6)]
        for (slot, field), (txt, sc) in zip(ab_meta, ab_rows):
            ab[slot][field] = (txt.strip(), float(sc))

        # 2. Batch recognize 72 stat-tab numeric fields with pure-ASCII rec_en
        num_crops, num_meta = [], []
        raw_st_boxes = {}
        for slot, (ox, oy) in enumerate(CARD_ORIGINS):
            for field, (a, b, c, d) in STAT_BOXES.items():
                raw_crop = warped_st[int(oy + CARD_H * b):int(oy + CARD_H * d), int(ox + CARD_W * a):int(ox + CARD_W * c)]
                raw_st_boxes[(slot, field)] = raw_crop
                sub, _ = smart_tight_crop(raw_crop, is_number=True, allow_empty=False)
                num_crops.append(sub)
                num_meta.append((slot, field))
        num_rows, _ = en_engine.text_recognizer(num_crops) if num_crops else ([], None)
        st = [{f: (None, 0.0, '') for f in STAT_BOXES} for _ in range(6)]
        for (slot, field), (txt, sc) in zip(num_meta, num_rows):
            cleaned = txt.strip().replace('O', '0').replace('o', '0').replace('D', '0').replace('I', '1').replace('l', '1').replace('S', '5').replace('B', '8')
            m_num = re.search(r'\d+', cleaned)
            st[slot][field] = (int(m_num.group(0)) if m_num else None, float(sc), txt.strip())

        # 2b. Targeted 2x CLAHE re-read on unparsed/low-confidence numbers & text
        rr_num_crops, rr_num_meta = [], []
        for slot in range(6):
            for field in STAT_BOXES:
                val, sc, _ = st[slot][field]
                if val is None or sc < 0.72:
                    rr_num_crops.append(enhance_for_reread(raw_st_boxes[(slot, field)]))
                    rr_num_meta.append((slot, field))
        if rr_num_crops:
            rr_rows, _ = en_engine.text_recognizer(rr_num_crops)
            for (slot, field), (txt, sc) in zip(rr_num_meta, rr_rows):
                cleaned = txt.strip().replace('O', '0').replace('o', '0').replace('D', '0').replace('I', '1').replace('l', '1').replace('S', '5').replace('B', '8')
                m_num = re.search(r'\d+', cleaned)
                val = int(m_num.group(0)) if m_num else None
                if val is not None and (st[slot][field][0] is None or float(sc) > st[slot][field][1]):
                    st[slot][field] = (val, float(sc), txt.strip())

        item_matches: list[tuple[float, str | None]] = []
        rr_txt_crops, rr_txt_meta = [], []
        for slot in range(6):
            raw_it = ab[slot]['item'][0]
            it_sc, it_can = (1.0, '') if not raw_it else best_match(raw_it, dex.item_idx.keys(), dex.item_idx)
            item_matches.append((it_sc, it_can))
            if raw_it and it_sc < 0.85:
                rr_txt_crops.append(enhance_for_reread(raw_ab_boxes[(slot, 'item')]))
                rr_txt_meta.append((slot, 'item'))
            for field in ('ability', 'move0', 'move1', 'move2', 'move3'):
                txt, sc = ab[slot][field]
                if not txt or sc < 0.80:
                    rr_txt_crops.append(enhance_for_reread(raw_ab_boxes[(slot, field)]))
                    rr_txt_meta.append((slot, field))
        reread_ab = [{} for _ in range(6)]
        if rr_txt_crops:
            rr_rows, _ = text_engine.text_recognizer(rr_txt_crops)
            for (slot, field), (txt, sc) in zip(rr_txt_meta, rr_rows):
                if txt.strip():
                    reread_ab[slot][field] = (txt.strip(), float(sc))
                    if field == 'item':
                        sc2, can2 = best_match(txt.strip(), dex.item_idx.keys(), dex.item_idx)
                        if sc2 > item_matches[slot][0]:
                            item_matches[slot] = (sc2, can2)
                            ab[slot]['item'] = (txt.strip(), float(sc))

        # On compact Japanese labels the coloured edge of the move icon can
        # dominate the crop. Retry weak readings without the icon, accepting
        # only a complete dex spelling (including the usual kana folding).
        if lang == 'ja':
            retry = {}
            for slot, field in rr_txt_meta:
                if field.startswith('move') and ab[slot][field][1] < 0.65:
                    ink = _move_ink(raw_ab_boxes[slot, field])
                    if ink is not None:
                        retry[slot, field] = ink
            if retry:
                spellings = {jp_skeleton(names[2]) for names in dex.move_names.values() if names[2]}
                rows, _ = text_engine.text_recognizer(list(retry.values()))
                for (slot, field), (txt, sc) in zip(retry, rows):
                    sk = jp_skeleton(txt)
                    prev = reread_ab[slot].get(field, ('', 0.0))
                    if sc >= 0.45 and len(sk) >= 3 and sk in spellings and jp_skeleton(prev[0]) not in spellings:
                        reread_ab[slot][field] = (txt.strip(), float(sc))

        # 3. Jointly solve each slot via Lv.50 stat math + arrows + visual cues + closed dex
        members: list[dict[str, Any]] = []
        debug_slots: list[dict[str, Any]] = []
        for slot in range(6):
            actuals = {k: st[slot]['actual_' + k][0] for k in STATS}
            sps = {k: st[slot]['sp_' + k][0] for k in STATS}
            arrow_p, arrow_m = detect_nature_arrows(warped_st, slot)
            cues = detect_visual_cues(warped_ab, slot)
            raw_sp = ab[slot]['species'][0]
            raw_ab_cands = [c for c in (ab[slot]['ability'][0], reread_ab[slot].get('ability', ('', 0))[0]) if c]
            raw_it = ab[slot]['item'][0]
            it_sc, it_can = item_matches[slot]
            it_can = self._refine_lettered_mega_stone(raw_ab_boxes[(slot, 'item')], it_can, raw_it, dex)

            raw_move_cands = []
            for j in range(4):
                cands = [c for c in (ab[slot][f'move{j}'][0], reread_ab[slot].get(f'move{j}', ('', 0))[0]) if c]
                raw_move_cands.append(cands)

            best_cand = None
            for p in dex.pokemon:
                bs = p['stats']
                best_nat_tuple = None
                for nat, plus, minus in NATURES:
                    hits = 0
                    repaired_sp = dict(sps)
                    math_ok = True
                    for k in STATS:
                        mult = 1.0 if k == 'hp' else (1.1 if plus == k else 0.9 if minus == k else 1.0)
                        a_val, sp_val = actuals[k], sps[k]
                        if a_val is not None and sp_val is not None and 0 <= sp_val <= 32 and a_val == calc_stat(bs[k], sp_val, k == 'hp', mult):
                            hits += 1
                        elif a_val is not None:
                            sol = [cand_sp for cand_sp in range(33) if calc_stat(bs[k], cand_sp, k == 'hp', mult) == a_val]
                            if len(sol) == 1:
                                repaired_sp[k] = sol[0]
                            else:
                                math_ok = False
                        else:
                            math_ok = False
                    if hits < 4:
                        continue
                    sp_vals = [repaired_sp[k] for k in STATS]
                    if any(v is None or not (0 <= v <= 32) for v in sp_vals):
                        continue
                    sp_sum = sum(sp_vals)
                    if sp_sum > 66:
                        continue
                    arrow_bonus = 0.0
                    if arrow_p and arrow_m:
                        arrow_bonus = 0.7 if (plus == arrow_p and minus == arrow_m) else -0.35
                    elif not arrow_p and not arrow_m and plus is None:
                        arrow_bonus = 0.25
                    sum_bonus = 0.25 if sp_sum == 66 else 0.0
                    nat_score = hits * 2.0 + (1.0 if math_ok else 0.0) + arrow_bonus + sum_bonus
                    if best_nat_tuple is None or nat_score > best_nat_tuple[0]:
                        best_nat_tuple = (nat_score, hits, math_ok, nat, repaired_sp)
                if best_nat_tuple is None:
                    continue
                nat_score, hits, math_ok, nat, solved_sp = best_nat_tuple
                nr_sp, sk_sp = norm(clean_ocr_noise(raw_sp)), jp_skeleton(raw_sp)
                sp_sc = max((field_similarity(nr_sp, sk_sp, cn, cs) for cn, cs in p['label_idx']), default=0.0) if nr_sp else 0.0
                ab_sc, ab_can = max(
                    (best_match(ra, p['abilities'], dex.ability_idx) for ra in raw_ab_cands),
                    key=lambda x: x[0], default=(0.0, p['abilities'][0] if p['abilities'] else ''),
                )
                if not ab_can and p['abilities']:
                    ab_can = p['abilities'][0]
                p_moves = dex.learnsets.get(p['canonical'], set())
                mv_res = [
                    max((best_match(rm, p_moves, dex.move_idx) for rm in cands), key=lambda x: x[0]) if cands else (0.0, None)
                    for cands in raw_move_cands
                ]
                valid_mvs = [x for x in mv_res if x[1]]
                mv_sc = sum(x[0] for x in valid_mvs) / max(1, sum(1 for c in raw_move_cands if c))

                item_bonus = 0.0
                if it_can and it_can in dex.mega_item_to_base:
                    if p['canonical'] in dex.mega_item_to_base[it_can] or p['base_species'] in dex.mega_item_to_base[it_can]:
                        item_bonus = 1.6

                form_bonus = 0.0
                cname = p['canonical']
                if cues['gender'] == 'F' and cname.endswith('-F'):
                    form_bonus = 1.0
                elif cues['gender'] == 'M' and cname in dex.male_dimorphic_bases:
                    form_bonus = 1.0
                if 'Toxtricity-Low Key' in dex.by_canonical:
                    if cname == 'Toxtricity-Low Key' and cues['spr_blue'] > cues['spr_yellow'] * 1.5 and cues['spr_blue'] >= 15:
                        form_bonus = 1.0
                    elif cname == 'Toxtricity' and cues['spr_yellow'] > cues['spr_blue'] * 1.5 and cues['spr_yellow'] >= 15:
                        form_bonus = 1.0

                total = nat_score + 1.1 * sp_sc + 1.8 * ab_sc + 3.4 * mv_sc + item_bonus + form_bonus
                cand = (total, hits, math_ok, cname, nat, ab_can, [x[1] for x in mv_res], solved_sp, ab_sc, [x[0] for x in mv_res])
                if best_cand is None or cand[0] > best_cand[0]:
                    best_cand = cand

            if best_cand is None:
                raise TeamOcrError('unsolved_team')
            _, hits, math_ok, sp_can, nat, ab_can, move_slots, solved_sp, ab_sc, mv_scs = best_cand
            # Deduplicate moves while preserving order
            dedup_moves: list[str] = []
            for mv in move_slots:
                if mv and mv not in dedup_moves:
                    dedup_moves.append(mv)
            # For 2-char Chinese move/ability names on compressed 720p/bordered captures, a single
            # homoglyph slip caps SequenceMatcher at 0.50 (< 0.62). Once the species is locked by
            # all 6 exact Lv.50 stats (`hits == 6`), promote strictly unique positional matches
            # inside that species' legal learnset / ability list so valid sets do not false-warn.
            mv_scs_eff = list(mv_scs)
            ab_sc_eff = ab_sc
            if hits == 6:
                sp_abilities = dex.by_canonical[sp_can]['abilities']
                if ab_sc_eff < self.vlm_score_threshold and len(sp_abilities) > 1:
                    if lang == 'zh':
                        ab_pairs = [
                            (t, c)
                            for t, c in (ab[slot]['ability'], reread_ab[slot].get('ability', ('', 0.0)))
                            if t
                        ]
                        if _is_unique_cjk2_match(ab_pairs, ab_can, sp_abilities, dex.ability_idx):
                            ab_sc_eff = max(ab_sc_eff, 0.72)
                    # Rendered-glyph visual verification strictly over this locked species' 2..3 legal abilities
                    # rescues rare CJK/Kana characters dropped by PP-OCRv4 (e.g. Mr. Rime's `蹒跚`).
                    if ab_sc_eff < self.vlm_score_threshold:
                        vis_ab, vis_sc, _vis_m = _visual_match_legal_label(
                            raw_ab_boxes[(slot, 'ability')],
                            sp_abilities,
                            dex.ability_names,
                            lang,
                        )
                        if vis_ab:
                            ab_can = vis_ab
                            ab_sc_eff = max(ab_sc_eff, min(0.88, vis_sc + 0.10))
                sp_learnset = dex.learnsets.get(sp_can, set())
                if sp_learnset:
                    for j, (mv_j, sc_j) in enumerate(zip(move_slots, mv_scs_eff)):
                        if sc_j < self.vlm_score_threshold:
                            if lang == 'zh' and mv_j and len(dedup_moves) == 4:
                                mv_pairs = [
                                    (t, c)
                                    for t, c in (ab[slot][f'move{j}'], reread_ab[slot].get(f'move{j}', ('', 0.0)))
                                    if t
                                ]
                                if _is_unique_cjk2_match(mv_pairs, mv_j, sp_learnset, dex.move_idx):
                                    mv_scs_eff[j] = max(sc_j, 0.72)
                                    continue
                            vis_mv, vis_msc, _ = _visual_match_legal_label(
                                raw_ab_boxes[(slot, f'move{j}')],
                                sorted(sp_learnset),
                                dex.move_names,
                                lang,
                                min_score=0.66,
                                min_margin=0.14,
                            )
                            if vis_mv and (vis_mv == mv_j or vis_mv not in dedup_moves):
                                move_slots[j] = vis_mv
                                mv_scs_eff[j] = max(sc_j, min(0.88, vis_msc + 0.08))
                    dedup_moves = []
                    for mv in move_slots:
                        if mv and mv not in dedup_moves:
                            dedup_moves.append(mv)
            members.append({
                'species': sp_can,
                'item': it_can or '',
                'ability': ab_can or '',
                'nature': nat,
                'moves': dedup_moves,
                'spread': {k: int(solved_sp[k]) for k in STATS},
            })
            debug_slots.append({
                'hits': hits, 'math_ok': math_ok, 'stats_ok': _stats_confirmed(hits, math_ok, solved_sp),
                'ab_sc': ab_sc_eff, 'it_sc': it_sc,
                'mv_scs': mv_scs_eff, 'move_slots': list(move_slots),
                'raw_item': raw_it, 'raw_ab': raw_ab_cands, 'raw_moves': raw_move_cands,
            })

        # 4. Confidence-gated harnessed VLM refinement (only when low-confidence fields exist)
        source = 'local_ocr'
        vlm_tokens = 0
        needs_vlm = any(
            (m['item'] and d['it_sc'] < self.vlm_score_threshold)
            or (d['ab_sc'] < self.vlm_score_threshold and len(dex.by_canonical[m['species']]['abilities']) > 1)
            or any(sc < self.vlm_score_threshold for sc in d['mv_scs'])
            for m, d in zip(members, debug_slots)
        )
        if self.enable_vlm_fallback and needs_vlm:
            if on_stage:
                on_stage('vlm_refine')
            applied, vlm_tokens = self._vlm_refine(warped_ab, members, debug_slots, lang, dex)
            if applied:
                source = 'local_ocr+vlm'

        # 5. Final legality sanity check & structured user-facing warnings
        warnings: list[str] = []
        for i, (m, d) in enumerate(zip(members, debug_slots), 1):
            if not m['moves']:
                raise TeamOcrError('unsolved_team')
            slot_issues = []
            if not d['stats_ok']:
                slot_issues.append('stats')
            if m['item'] and d['it_sc'] < self.vlm_score_threshold:
                slot_issues.append('item')
            if d['ab_sc'] < self.vlm_score_threshold and len(dex.by_canonical[m['species']]['abilities']) > 1:
                slot_issues.append('ability')
            if len(m['moves']) < 4 or any(sc < self.vlm_score_threshold for sc in d['mv_scs']):
                slot_issues.append('moves')
            if slot_issues:
                warnings.append(f'slot_{i}:' + ','.join(slot_issues))

        return {
            'schema': 'team-ocr.v1',
            'lang': lang,
            'source': source,
            'elapsed_ms': round((time.perf_counter() - t0) * 1000, 1),
            'vlm_tokens': vlm_tokens,
            'warnings': warnings,
            'pokemon': members,
        }

    def recognize_image_bytes(
        self,
        images: list[bytes],
        *,
        on_stage: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(images, (list, tuple)) or len(images) != 2:
            raise TeamOcrError('need_two_images')
        frame_a = decode_image_bytes(images[0])
        frame_b = decode_image_bytes(images[1])
        return self.recognize_frames(frame_a, frame_b, on_stage=on_stage)


_SHARED_LOCK = threading.Lock()
_SHARED_ENGINE: TeamImageOCR | None = None


def shared_engine() -> TeamImageOCR:
    global _SHARED_ENGINE
    if _SHARED_ENGINE is None:
        with _SHARED_LOCK:
            if _SHARED_ENGINE is None:
                threads = int(os.environ.get('QD_TEAM_OCR_THREADS', '2'))
                _SHARED_ENGINE = TeamImageOCR(threads=threads)
    return _SHARED_ENGINE


def recognize_base64_pair(
    images: list[str],
    *,
    on_stage: Callable[[str], None] | None = None,
    engine: TeamImageOCR | None = None,
) -> dict[str, Any]:
    if not isinstance(images, list) or len(images) != 2:
        raise TeamOcrError('need_two_images')
    eng = engine or shared_engine()
    if not eng.is_available():
        raise TeamOcrError('not_configured')
    raw_pair = [decode_base64_image(item) for item in images]
    return eng.recognize_image_bytes(raw_pair, on_stage=on_stage)
