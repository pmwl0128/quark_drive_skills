"""Official-game main-perspective battle replay deduction engine (M0–M4).

Zero coupling to `model_train/`.
All battle facts come exclusively from the four public skills (`dex`, `meta`, `ncp`, `team`).
"""
from __future__ import annotations

__all__ = ["dex_runtime", "ncp_pool", "team_index"]
