"""Public NCP speedline transport, independent of the damage-cache caller identity."""
from __future__ import annotations

import hashlib as _hashlib
import importlib.util as _importlib_util
import json
import os
from pathlib import Path
import subprocess
import sys

from ncplink import NcpUnavailable


def _sibling_load_core():
    sk_path = Path(__file__).resolve().with_name("stat_keys.py").resolve()
    existing = sys.modules.get("stat_keys")
    if existing is not None and getattr(existing, "__file__", None):
        try:
            if Path(existing.__file__).resolve() == sk_path:
                return existing.load_core
        except OSError:
            pass
    tag = _hashlib.sha256(str(sk_path).encode("utf-8")).hexdigest()[:12]
    mod_name = f"_team_stat_keys_{tag}"
    mod = sys.modules.get(mod_name)
    if mod is None:
        spec = _importlib_util.spec_from_file_location(mod_name, sk_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load sibling stat_keys at {sk_path}")
        mod = _importlib_util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            sys.modules.pop(mod_name, None)
            raise
    return mod.load_core


load_core = _sibling_load_core()
import worker

SCRIPTS = Path(__file__).resolve().parents[2] / "ncp-damage-calculator/scripts"
PY = SCRIPTS / "ncp-speedline-api.py"
JS = SCRIPTS / "ncp-speedline-api.js"

_INPROC_POOL = None


def _inprocess_speed_batch(requests: list[dict]) -> list[dict] | None:
    """In-process speedline execution via ``quark_core.adapters.calc_host.NcpCalcPool`` (default on;
    set ``CHAMP_INPROCESS_SPEED=0`` to force subprocess transport)."""
    global _INPROC_POOL
    if os.environ.get("CHAMP_INPROCESS_SPEED", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    try:
        calc_host = load_core("adapters.calc_host")
        if not calc_host.QUICKJS_AVAILABLE:
            return None
        if _INPROC_POOL is None:
            _INPROC_POOL = calc_host.NcpCalcPool(
                ncp_scripts_dir=SCRIPTS,
                with_speed=True,
                with_inference=False,
            )
        return _INPROC_POOL.speed_batch(requests)
    except Exception:  # noqa: BLE001 — degrade cleanly to worker/subprocess path
        return None


def speed_batch(requests: list[dict]) -> list[dict]:
    """Return one result/error per speed point, reusing in-process pool or resident worker."""
    if not requests:
        return []
    result = _inprocess_speed_batch(requests)
    payload = json.dumps(requests)
    last_error = "no speedline runtime available"
    if result is None and worker.session_active():
        try:
            _, stdout = worker.run_python("ncp-speed", PY, ["batch"], payload)
            result = json.loads(stdout)
        except (worker.WorkerError, json.JSONDecodeError):
            pass
    if result is None:
        for argv, entry in (([sys.executable, str(PY), "batch"], PY), (["node", str(JS), "batch"], JS)):
            if not entry.is_file():
                continue
            try:
                proc = subprocess.run(argv, input=payload, capture_output=True, text=True, encoding="utf-8")
                result = json.loads(proc.stdout)
                break
            except (OSError, json.JSONDecodeError) as exc:
                last_error = str(exc)
    if result is None:
        raise NcpUnavailable(last_error)
    if not isinstance(result, list) or len(result) != len(requests) or any(not isinstance(r, dict) for r in result):
        raise NcpUnavailable("speedline batch did not return one result per input")
    return result
