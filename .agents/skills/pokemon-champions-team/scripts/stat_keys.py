"""Canonical SP keys at the public team boundary; legacy short keys are input-only."""
from __future__ import annotations

import hashlib
import importlib
import importlib.util
from pathlib import Path
import sys
from typing import Any

_REQUIRED_CORE_API_VERSION = 1


def _validate_core_api_version(mod: Any, resolved_init: Path) -> Any:
    api_version = getattr(mod, "CORE_API_VERSION", None)
    if type(api_version) is not int or api_version != _REQUIRED_CORE_API_VERSION:
        raise ImportError(
            f"incompatible sibling 'quark_core' at {resolved_init}: "
            f"CORE_API_VERSION={api_version!r} (expected {_REQUIRED_CORE_API_VERSION})",
            name="quark_core",
        )
    return mod


def _load_sibling_quark_core():
    """Import ``quark_core`` strictly from the sibling skills root without mutating ``sys.path``."""
    skills_root = Path(__file__).resolve().parents[2]
    core_init = skills_root / "quark_core" / "__init__.py"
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
            return _validate_core_api_version(existing, resolved_init)
        # Another skills tree already owns `sys.modules["quark_core"]`: give this tree a unique
        # package name so relative submodule imports inside `quark_core` stay isolated to this tree.
        digest = hashlib.sha256(str(resolved_init).encode("utf-8")).hexdigest()[:12]
        mod_name = f"_quark_core_{digest}"
        cached = sys.modules.get(mod_name)
        if cached is not None:
            cached_file = getattr(cached, "__file__", None)
            if cached_file and Path(cached_file).resolve() == resolved_init:
                return _validate_core_api_version(cached, resolved_init)
    else:
        mod_name = "quark_core"

    spec = importlib.util.spec_from_file_location(
        mod_name,
        resolved_init,
        submodule_search_locations=[str(resolved_init.parent)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load sibling 'quark_core' from {resolved_init}", name="quark_core")
    mod = importlib.util.module_from_spec(spec)
    prefix = f"{mod_name}."
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
        return _validate_core_api_version(mod, resolved_init)
    except BaseException:
        for key in list(sys.modules):
            if key == mod_name or key.startswith(prefix):
                sys.modules.pop(key, None)
        raise


_quark_core = _load_sibling_quark_core()
LEGACY_STATS = _quark_core.LEGACY_STATS
ENGINE_STATS = _quark_core.ENGINE_STATS
canonical_spread = _quark_core.canonical_spread


def load_core(submodule: str | None = None) -> Any:
    """Return the loaded sibling ``quark_core`` package or one of its submodules."""
    if not submodule:
        return _quark_core
    return importlib.import_module(f"{_quark_core.__name__}.{submodule}")


def canonical_spreads(value: Any) -> Any:
    """Copy a public set/frame view without changing unrelated dictionary keys."""
    if isinstance(value, list):
        return [canonical_spreads(v) for v in value]
    if isinstance(value, dict):
        return {k: canonical_spread(v) if k in {"sps", "spread"} and isinstance(v, dict)
                else canonical_spreads(v) for k, v in value.items()}
    return value


def engine_spread(spread: dict[str, Any]) -> dict[str, Any]:
    """Accept either public/legacy keys once, before the internal SP search touches them."""
    return {ENGINE_STATS.get(k, k): v for k, v in canonical_spread(spread).items()}
