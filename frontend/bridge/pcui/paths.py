"""Skill CLI locations + the bridge's per-user data directory."""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
import os
import sys
from pathlib import Path
from typing import Any

_PARENTS = Path(__file__).resolve().parents
# Repo layout: frontend/bridge/pcui/paths.py -> project root three levels up. An installed wheel
# or frozen desktop sidecar overrides via PCUI_SKILLS_ROOT; guard shallow install paths (< 4 parents).
PROJECT_ROOT = _PARENTS[3] if len(_PARENTS) > 3 else _PARENTS[-1]
SKILLS_ROOT = Path(os.environ.get("PCUI_SKILLS_ROOT", PROJECT_ROOT / ".agents" / "skills")).expanduser().resolve()


def skill_cwd() -> Path:
    """Working directory for spawned skill subprocesses (safe under wheels, release bundles, and frozen sidecars)."""
    explicit_root = bool(os.environ.get("PCUI_SKILLS_ROOT", "").strip())
    if (getattr(sys, "frozen", False) or explicit_root) and SKILLS_ROOT.parent.is_dir():
        return SKILLS_ROOT.parent
    if (PROJECT_ROOT / ".agents" / "skills").is_dir():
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


_REQUIRED_CORE_API_VERSION = 1


def load_quark_core(submodule: str | None = None, *, skills_root: Path | None = None) -> Any:
    """Import sibling ``quark_core`` (or a submodule) strictly from ``SKILLS_ROOT`` without mutating ``sys.path``."""
    root = (skills_root or SKILLS_ROOT).expanduser().resolve()
    core_init = root / "quark_core" / "__init__.py"
    if not core_init.is_file():
        raise ModuleNotFoundError(
            f"missing sibling shared package 'quark_core' at {core_init.parent} "
            f"(required CORE_API_VERSION={_REQUIRED_CORE_API_VERSION})",
            name="quark_core",
        )
    resolved_init = core_init.resolve()
    existing = sys.modules.get("quark_core")
    if existing is not None:
        existing_file = getattr(existing, "__file__", None)
        if existing_file and Path(existing_file).resolve() == resolved_init:
            pkg_name = "quark_core"
            pkg_mod = existing
        else:
            digest = hashlib.sha256(str(resolved_init).encode("utf-8")).hexdigest()[:12]
            pkg_name = f"_quark_core_{digest}"
            pkg_mod = sys.modules.get(pkg_name)
    else:
        pkg_name = "quark_core"
        pkg_mod = None

    if pkg_mod is None:
        spec = importlib.util.spec_from_file_location(
            pkg_name,
            resolved_init,
            submodule_search_locations=[str(resolved_init.parent)],
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load sibling 'quark_core' from {resolved_init}", name="quark_core")
        mod = importlib.util.module_from_spec(spec)
        prefix = f"{pkg_name}."
        sys.modules[pkg_name] = mod
        try:
            spec.loader.exec_module(mod)
            api_version = getattr(mod, "CORE_API_VERSION", None)
            if type(api_version) is not int or api_version != _REQUIRED_CORE_API_VERSION:
                raise ImportError(
                    f"incompatible sibling 'quark_core' at {resolved_init}: "
                    f"CORE_API_VERSION={api_version!r} (expected {_REQUIRED_CORE_API_VERSION})",
                    name="quark_core",
                )
            pkg_mod = mod
        except BaseException:
            for key in list(sys.modules):
                if key == pkg_name or key.startswith(prefix):
                    sys.modules.pop(key, None)
            raise
    else:
        api_version = getattr(pkg_mod, "CORE_API_VERSION", None)
        if type(api_version) is not int or api_version != _REQUIRED_CORE_API_VERSION:
            raise ImportError(
                f"incompatible sibling 'quark_core' at {resolved_init}: "
                f"CORE_API_VERSION={api_version!r} (expected {_REQUIRED_CORE_API_VERSION})",
                name="quark_core",
            )

    if not submodule:
        return pkg_mod
    return importlib.import_module(f"{pkg_name}.{submodule}")
