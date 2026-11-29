"""Reusable official 16:9 Pokémon Champions battle video ingestion package.

Strictly separated from `pcui.replay` (zero CV/OCR/ffmpeg dependency on the inference server).
Consumes clean 16:9 gameplay videos + user-supplied `mineTeam` and emits portable
`quark_drive_replay_snapshot.v1` documents for `/api/replay/v1`.
"""
from __future__ import annotations

from .dex_lookup import VideoDex
from .types import IngestDiagnostics, IngestResult, PreviewInfo

__all__ = [
    "IngestDiagnostics",
    "IngestResult",
    "PreviewInfo",
    "VideoDex",
    "ingest_battle_video",
]


def __getattr__(name: str):
    if name == "ingest_battle_video":
        from .pipeline import ingest_battle_video
        return ingest_battle_video
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
