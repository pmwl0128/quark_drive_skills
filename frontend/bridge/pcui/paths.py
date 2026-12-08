"""Skill CLI locations + the bridge's per-user data directory."""
from __future__ import annotations

import os
import sys
from pathlib import Path

# Repo layout: frontend/bridge/pcui/paths.py -> project root three levels up. An installed wheel
# or frozen desktop sidecar overrides via PCUI_SKILLS_ROOT; the dev tree just works.
PROJECT_ROOT = Path(__file__).resolve().parents[3]
SKILLS_ROOT = Path(os.environ.get("PCUI_SKILLS_ROOT", PROJECT_ROOT / ".agents" / "skills"))


def skill_cwd() -> Path:
    """Working directory for spawned skill subprocesses (safe under frozen desktop bundles)."""
    if getattr(sys, "frozen", False) and SKILLS_ROOT.parent.is_dir():
        return SKILLS_ROOT.parent
    if PROJECT_ROOT.is_dir():
        return PROJECT_ROOT
    if SKILLS_ROOT.parent.is_dir():
        return SKILLS_ROOT.parent
    return Path.cwd()


def python_script_cmd(script: Path, *args: str) -> list[str]:
    """Build argv to execute a Python script in both normal and PyInstaller-frozen environments."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "--exec-script", str(script), *args]
    return [sys.executable, str(script), *args]

CLIS: dict[str, Path] = {
    "dex": SKILLS_ROOT / "pokemon-champions-dex/scripts/champdex.py",
    "meta": SKILLS_ROOT / "pokemon-champions-meta/scripts/meta_query.py",
    "calc": SKILLS_ROOT / "ncp-damage-calculator/scripts/ncp-calc-api.py",
    "speedline": SKILLS_ROOT / "ncp-damage-calculator/scripts/ncp-speedline-api.py",
    "team": SKILLS_ROOT / "pokemon-champions-team/scripts/team.py",
    "inference": SKILLS_ROOT / "ncp-damage-calculator/scripts/ncp-infer-case.py",
}
# Query CLIs get resident workers; team deliberately does NOT (frontend/design.md §4.1 🚩:
# out-of-session team calls cold-start sibling skills anyway — batch through `session`).
WORKER_CLIS = ("dex", "meta", "calc", "speedline")

META_DATA = SKILLS_ROOT / "pokemon-champions-meta/data"


def data_dir() -> Path:
    d = Path(os.environ.get("PCUI_DATA_DIR", Path.home() / ".pokemon-champions"))
    d.mkdir(parents=True, exist_ok=True)
    return d
