"""Clean 16:9 standard video frame source backed by `imageio-ffmpeg` / `ffmpeg`.

Decodes any standard 16:9 official game recording at a requested sampling FPS and normalizes
frames to a canonical 16:9 working resolution (default `1280x720`, BGR uint8) so downstream
layout coordinates, color thresholds, and OCR sizing behave identically across 720p/1080p/4K inputs.
"""
from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import numpy as np


@dataclass(frozen=True)
class VideoMeta:
    path: Path
    width: int
    height: int
    fps: float
    frame_count: int
    duration_sec: float


def resolve_ffmpeg_exe() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg  # type: ignore[import-not-found]
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception as exc:
        raise RuntimeError(
            "ffmpeg executable not found in PATH and `imageio-ffmpeg` is not installed"
        ) from exc


def probe_video(path: str | Path) -> VideoMeta:
    import cv2  # type: ignore[import-not-found]

    p = Path(path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"video file not found: {p}")
    cap = cv2.VideoCapture(str(p))
    if not cap.isOpened():
        raise RuntimeError(f"cannot open video: {p}")
    try:
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 30.0)
        nframes = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        dur = (nframes / fps) if (fps > 0 and nframes > 0) else 0.0
    finally:
        cap.release()
    return VideoMeta(path=p, width=w, height=h, fps=fps, frame_count=nframes, duration_sec=dur)


def iter_frames(
    path: str | Path,
    *,
    fps: float = 2.0,
    start_sec: float = 0.0,
    end_sec: float | None = None,
    out_width: int = 1280,
    out_height: int = 720,
) -> Iterator[tuple[float, np.ndarray]]:
    """Stream BGR frames from a standard 16:9 game recording using an ffmpeg pipe."""
    ff = resolve_ffmpeg_exe()
    p = Path(path).resolve()
    cmd = [ff, "-hide_banner", "-loglevel", "error"]
    if start_sec > 0.0:
        cmd += ["-ss", f"{start_sec:.3f}"]
    if end_sec is not None and end_sec > start_sec:
        cmd += ["-t", f"{end_sec - start_sec:.3f}"]
    cmd += [
        "-i", str(p),
        "-vf", f"fps={fps},scale={out_width}:{out_height}",
        "-f", "rawvideo",
        "-pix_fmt", "bgr24",
        "-",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None
    frame_bytes = out_width * out_height * 3
    idx = 0
    try:
        while True:
            buf = proc.stdout.read(frame_bytes)
            if len(buf) < frame_bytes:
                break
            t = start_sec + idx / fps
            idx += 1
            frame = np.frombuffer(buf, dtype=np.uint8).reshape(out_height, out_width, 3)
            yield t, frame
    finally:
        try:
            proc.stdout.close()
        except Exception:
            pass
        proc.wait()


def extract_single_frame(
    path: str | Path,
    timestamp_sec: float,
    *,
    out_width: int = 1280,
    out_height: int = 720,
) -> np.ndarray | None:
    """Decode one exact frame at `timestamp_sec` normalized to `out_width x out_height` BGR."""
    ff = resolve_ffmpeg_exe()
    cmd = [
        ff, "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, timestamp_sec):.3f}",
        "-i", str(Path(path).resolve()),
        "-frames:v", "1",
        "-vf", f"scale={out_width}:{out_height}",
        "-f", "rawvideo",
        "-pix_fmt", "bgr24",
        "-",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    expected = out_width * out_height * 3
    if len(proc.stdout) != expected:
        return None
    return np.frombuffer(proc.stdout, dtype=np.uint8).reshape(out_height, out_width, 3).copy()
