"""Thread-local resident `quickjs-ng` engine pool powered by Pokémon Showdown Champions (`mod: champions`).

By default (`backend="showdown"`), all damage rolls, speed lines, multi-hit/Parental Bond/Friend Guard
partner mechanics, full-turn Showdown replay verification, and post-match What-If multi-turn
simulations execute in-process via the self-contained Showdown Champions IIFE bundle
(`showdown_sim.bundle.js`, built declaratively from upstream `smogon/pokemon-showdown` via
`dev/update/calc/build_showdown_bundle.mjs`), alongside `inference_core.bundle.js` for survival
censoring / move-classification helpers.

Optional `backend="smogon"` (`@smogon/calc` gen 0) and `backend="ncp"` modes remain available as
independent cross-family oracles; even when a caller selects `smogon`/`ncp` for single-frame math,
Showdown full-turn simulation and verification are still served via the Showdown runtime.
"""
from __future__ import annotations

import hashlib
import json
import sys
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Literal

import quickjs  # type: ignore[import-not-found]

from ..paths import SKILLS_ROOT

_REPLAY_DIR = Path(__file__).resolve().parent
SHOWDOWN_BUNDLE = _REPLAY_DIR / "showdown_sim.bundle.js"
SHOWDOWN_MECHANICS = _REPLAY_DIR / "dex_mechanics.json"
SHOWDOWN_MANIFEST = _REPLAY_DIR / "showdown_sim.manifest.json"
SMOGON_BUNDLE = _REPLAY_DIR / "smogon_calc.bundle.js"
SMOGON_MANIFEST = _REPLAY_DIR / "smogon_calc.manifest.json"
_NCP_SCRIPTS = SKILLS_ROOT / "ncp-damage-calculator/scripts"
_INFERENCE_CORE = _NCP_SCRIPTS / "inference_core.bundle.js"


def _import_ncp_engine():
    if str(_NCP_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(_NCP_SCRIPTS))
    import ncp_engine  # type: ignore[import-not-found]
    return ncp_engine


class _ShowdownThreadRuntime:
    """One thread-local quickjs-ng context running Pokémon Showdown Champions + shared inference_core."""

    def __init__(self, bundle_src: str, inference_src: str) -> None:
        self.ctx = quickjs.Context()
        self.ctx.eval(bundle_src)
        self.ctx.eval(inference_src)
        self._version_info = self.ctx.eval(
            "(function(){ return JSON.stringify(ShowdownChampionsSim.versionInfo()); })"
        )
        self._calc_one = self.ctx.eval(
            "(function(raw){ return JSON.stringify(ShowdownChampionsSim.calcMoveExact(JSON.parse(raw))); })"
        )
        self._calc_batch = self.ctx.eval(
            "(function(raw){ return JSON.stringify(ShowdownChampionsSim.calcMoveBatch(JSON.parse(raw))); })"
        )
        self._calc_sweep = self.ctx.eval(
            "(function(raw){ return JSON.stringify(ShowdownChampionsSim.calcMoveSweep(JSON.parse(raw))); })"
        )
        self._speed_one = self.ctx.eval(
            "(function(raw){ return JSON.stringify(ShowdownChampionsSim.evalSpeedExact(JSON.parse(raw))); })"
        )
        self._speed_batch = self.ctx.eval(
            "(function(raw){ return JSON.stringify(ShowdownChampionsSim.evalSpeedBatch(JSON.parse(raw))); })"
        )
        self._simulate_turn = self.ctx.eval(
            "(function(raw){ return JSON.stringify(ShowdownChampionsSim.simulateTurn(JSON.parse(raw))); })"
        )
        self._verify_batch = self.ctx.eval(
            "(function(raw){ return JSON.stringify(ShowdownChampionsSim.verifyCandidateBatch(JSON.parse(raw))); })"
        )
        self._inspect_hydrated = self.ctx.eval(
            "(function(raw){ return JSON.stringify(ShowdownChampionsSim.inspectHydratedState(JSON.parse(raw))); })"
        )
        self._max_hp = self.ctx.eval(
            "(function(sp, hpSp){ return ShowdownChampionsSim.maxHP(sp, hpSp); })"
        )
        self._species_info = self.ctx.eval(
            "(function(sp){ return JSON.stringify(ShowdownChampionsSim.speciesInfo(sp)); })"
        )
        self._run_inf = self.ctx.eval(
            "(function(raw){ return JSON.stringify(QuarkInferenceCore.runModel(JSON.parse(raw))); })"
        )

    def version_info(self) -> dict[str, Any]:
        return json.loads(self._version_info())

    def calc_one(self, payload_json: str) -> dict[str, Any]:
        return json.loads(self._calc_one(payload_json))

    def calc_batch(self, payload_json: str) -> list[dict[str, Any]]:
        return json.loads(self._calc_batch(payload_json))

    def calc_sweep(self, payload_json: str) -> dict[str, Any]:
        return json.loads(self._calc_sweep(payload_json))

    def speed_one(self, payload_json: str) -> dict[str, Any]:
        return json.loads(self._speed_one(payload_json))

    def speed_batch(self, payload_json: str) -> list[dict[str, Any]]:
        return json.loads(self._speed_batch(payload_json))

    def simulate_turn(self, payload_json: str) -> dict[str, Any]:
        return json.loads(self._simulate_turn(payload_json))

    def verify_batch(self, payload_json: str) -> list[dict[str, Any]]:
        return json.loads(self._verify_batch(payload_json))

    def inspect_hydrated(self, payload_json: str) -> dict[str, Any]:
        return json.loads(self._inspect_hydrated(payload_json))

    def max_hp(self, species: str, hp_sp: int) -> int:
        res = self._max_hp(species, int(hp_sp))
        if res is None:
            raise ValueError(f"unknown species in Showdown Champions: {species!r}")
        return int(res)

    def resolve_species(self, species: str) -> dict[str, Any]:
        info = json.loads(self._species_info(species))
        if info is None:
            return {"ok": False, "psName": None}
        return {"ok": True, "psName": info["name"], "baseStats": info["baseStats"]}

    def run_inference(self, payload_json: str) -> Any:
        return json.loads(self._run_inf(payload_json))


class _SmogonThreadRuntime:
    """One thread-local quickjs-ng context running @smogon/calc gen 0 + shared inference_core."""

    def __init__(self, bundle_src: str, inference_src: str) -> None:
        self.ctx = quickjs.Context()
        self.ctx.eval(bundle_src)
        self.ctx.eval(inference_src)
        self._calc_one = self.ctx.eval(
            "(function(raw){ return JSON.stringify(SmogonCalcChampions.calcOne(JSON.parse(raw))); })"
        )
        self._calc_batch = self.ctx.eval(
            "(function(raw){ return JSON.stringify(SmogonCalcChampions.calcBatch(JSON.parse(raw))); })"
        )
        self._speed_one = self.ctx.eval(
            "(function(raw){ return JSON.stringify(SmogonCalcChampions.speedOne(JSON.parse(raw))); })"
        )
        self._speed_batch = self.ctx.eval(
            "(function(raw){ return JSON.stringify(SmogonCalcChampions.speedBatch(JSON.parse(raw))); })"
        )
        self._max_hp = self.ctx.eval(
            "(function(sp, hpSp){ return SmogonCalcChampions.maxHP(sp, hpSp); })"
        )
        self._resolve_species = self.ctx.eval(
            "(function(sp){ return JSON.stringify(SmogonCalcChampions.resolveSpecies(sp)); })"
        )
        self._run_inf = self.ctx.eval(
            "(function(raw){ return JSON.stringify(QuarkInferenceCore.runModel(JSON.parse(raw))); })"
        )

    def calc_one(self, payload_json: str) -> dict[str, Any]:
        return json.loads(self._calc_one(payload_json))

    def calc_batch(self, payload_json: str) -> list[dict[str, Any]]:
        return json.loads(self._calc_batch(payload_json))

    def speed_one(self, payload_json: str) -> dict[str, Any]:
        return json.loads(self._speed_one(payload_json))

    def speed_batch(self, payload_json: str) -> list[dict[str, Any]]:
        return json.loads(self._speed_batch(payload_json))

    def max_hp(self, species: str, hp_sp: int) -> int:
        return int(self._max_hp(species, int(hp_sp)))

    def resolve_species(self, species: str) -> dict[str, Any]:
        return json.loads(self._resolve_species(species))

    def run_inference(self, payload_json: str) -> Any:
        return json.loads(self._run_inf(payload_json))


class NcpEnginePool:
    """Thread-local resident battle engine pool (default backend: Pokémon Showdown Champions)."""

    def __init__(
        self,
        *,
        backend: Literal["showdown", "smogon", "ncp"] = "showdown",
        calc_cache_size: int = 8192,
        speed_cache_size: int = 4096,
    ) -> None:
        self.backend: Literal["showdown", "smogon", "ncp"] = backend
        self._local = threading.local()
        self._calc_cache_size = calc_cache_size
        self._speed_cache_size = speed_cache_size
        self._calc_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._speed_cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._cache_lock = threading.Lock()
        self._digest: str | None = None
        self._showdown_src = SHOWDOWN_BUNDLE.read_text(encoding="utf-8") if SHOWDOWN_BUNDLE.is_file() else ""
        self._inference_src = _INFERENCE_CORE.read_text(encoding="utf-8")
        if backend == "showdown":
            if not self._showdown_src:
                raise RuntimeError(f"missing Showdown Champions bundle: {SHOWDOWN_BUNDLE}")
            self._smogon_src = ""
            self._ncp = None
        elif backend == "smogon":
            self._smogon_src = SMOGON_BUNDLE.read_text(encoding="utf-8")
            self._ncp = None
        else:
            self._smogon_src = ""
            self._ncp = _import_ncp_engine()

    def _runtime(self):
        rt = getattr(self._local, "runtime", None)
        if rt is None:
            if self.backend == "showdown":
                rt = _ShowdownThreadRuntime(self._showdown_src, self._inference_src)
            elif self.backend == "smogon":
                rt = _SmogonThreadRuntime(self._smogon_src, self._inference_src)
            else:
                rt = self._ncp.Engine(with_speed=True, with_inference=True)
            self._local.runtime = rt
        return rt

    def _showdown_runtime(self) -> _ShowdownThreadRuntime:
        if self.backend == "showdown":
            return self._runtime()
        rt = getattr(self._local, "showdown_runtime", None)
        if rt is None:
            if not self._showdown_src:
                raise RuntimeError(f"missing Showdown Champions bundle: {SHOWDOWN_BUNDLE}")
            rt = _ShowdownThreadRuntime(self._showdown_src, self._inference_src)
            self._local.showdown_runtime = rt
        return rt

    def engine_identity(self) -> dict[str, Any]:
        if self.backend == "showdown":
            meta = json.loads(SHOWDOWN_MANIFEST.read_text(encoding="utf-8")) if SHOWDOWN_MANIFEST.is_file() else {}
            return {
                "engine": "pokemon-showdown-champions",
                "mod": meta.get("mod", "champions"),
                "upstreamCommit": meta.get("upstreamCommit"),
                "digest": self.engine_digest(),
            }
        if self.backend == "smogon":
            meta = json.loads(SMOGON_MANIFEST.read_text(encoding="utf-8")) if SMOGON_MANIFEST.is_file() else {}
            return {
                "engine": "smogon/damage-calc",
                "gen": 0,
                "upstreamCommit": meta.get("upstream_commit"),
                "digest": self.engine_digest(),
            }
        return {"engine": "ncp-vgc-calc", "digest": self.engine_digest()}

    def engine_digest(self) -> str:
        if self._digest is None:
            if self.backend == "showdown":
                h = hashlib.sha256()
                h.update(SHOWDOWN_BUNDLE.read_bytes())
                h.update(b"\0")
                h.update(_INFERENCE_CORE.read_bytes())
                if SHOWDOWN_MECHANICS.is_file():
                    h.update(b"\0")
                    h.update(SHOWDOWN_MECHANICS.read_bytes())
                self._digest = f"showdown:{h.hexdigest()}"
            elif self.backend == "smogon":
                h = hashlib.sha256()
                h.update(SMOGON_BUNDLE.read_bytes())
                h.update(b"\0")
                h.update(_INFERENCE_CORE.read_bytes())
                self._digest = h.hexdigest()
            else:
                from ..capabilities import calc_engine_digest
                self._digest = calc_engine_digest()
        return self._digest

    def resolve_species(self, species: str) -> dict[str, Any]:
        if self.backend in ("showdown", "smogon"):
            return self._runtime().resolve_species(species)
        return {"ok": True, "psName": species}

    def calc_one(self, payload: dict[str, Any]) -> dict[str, Any]:
        key = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        with self._cache_lock:
            hit = self._calc_cache.get(key)
            if hit is not None:
                self._calc_cache.move_to_end(key)
                return hit
        rt = self._runtime()
        out = rt.calc_one(key) if self.backend in ("showdown", "smogon") else rt.run_calc("one", key)["output"]
        with self._cache_lock:
            self._calc_cache[key] = out
            self._calc_cache.move_to_end(key)
            while len(self._calc_cache) > self._calc_cache_size:
                self._calc_cache.popitem(last=False)
        return out

    def calc_batch(self, payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
        results: list[dict[str, Any] | None] = [None] * len(payloads)
        misses: list[tuple[int, str, dict[str, Any]]] = []
        with self._cache_lock:
            for idx, payload in enumerate(payloads):
                key = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                hit = self._calc_cache.get(key)
                if hit is not None:
                    self._calc_cache.move_to_end(key)
                    results[idx] = hit
                else:
                    misses.append((idx, key, payload))
        if misses:
            rt = self._runtime()
            raw_in = json.dumps([item[2] for item in misses], ensure_ascii=False, separators=(",", ":"))
            computed = (
                rt.calc_batch(raw_in)
                if self.backend in ("showdown", "smogon")
                else rt.run_calc("batch", raw_in)["output"]
            )
            with self._cache_lock:
                for (idx, key, _), out in zip(misses, computed):
                    results[idx] = out
                    self._calc_cache[key] = out
                    self._calc_cache.move_to_end(key)
                while len(self._calc_cache) > self._calc_cache_size:
                    self._calc_cache.popitem(last=False)
        return [
            r if r is not None else {"ok": False, "error": {"code": "engine_unavailable", "message": "missing calc output"}}
            for r in results
        ]

    def calc_sweep(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run a high-speed Showdown Champions single-Battle sweep across (ability x item x nature x sp 0..32)."""
        raw_in = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return self._showdown_runtime().calc_sweep(raw_in)

    def speed_one(self, payload: dict[str, Any]) -> dict[str, Any]:
        normalized = {**payload, "sps": {"spe": 0, **(payload.get("sps") or {})}}
        key = json.dumps(normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        with self._cache_lock:
            hit = self._speed_cache.get(key)
            if hit is not None:
                self._speed_cache.move_to_end(key)
                return hit
        rt = self._runtime()
        out = rt.speed_one(key) if self.backend in ("showdown", "smogon") else rt.run_speed("one", key)["output"]
        with self._cache_lock:
            self._speed_cache[key] = out
            self._speed_cache.move_to_end(key)
            while len(self._speed_cache) > self._speed_cache_size:
                self._speed_cache.popitem(last=False)
        return out

    def speed_batch(self, payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
        results: list[dict[str, Any] | None] = [None] * len(payloads)
        misses: list[tuple[int, str, dict[str, Any]]] = []
        with self._cache_lock:
            for idx, raw in enumerate(payloads):
                normalized = {**raw, "sps": {"spe": 0, **(raw.get("sps") or {})}}
                key = json.dumps(normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                hit = self._speed_cache.get(key)
                if hit is not None:
                    self._speed_cache.move_to_end(key)
                    results[idx] = hit
                else:
                    misses.append((idx, key, normalized))
        if misses:
            rt = self._runtime()
            raw_in = json.dumps([item[2] for item in misses], ensure_ascii=False, separators=(",", ":"))
            computed = (
                rt.speed_batch(raw_in)
                if self.backend in ("showdown", "smogon")
                else rt.run_speed("batch", raw_in)["output"]
            )
            with self._cache_lock:
                for (idx, key, _), out in zip(misses, computed):
                    results[idx] = out
                    self._speed_cache[key] = out
                    self._speed_cache.move_to_end(key)
                while len(self._speed_cache) > self._speed_cache_size:
                    self._speed_cache.popitem(last=False)
        return [
            r if r is not None else {"ok": False, "error": {"code": "engine_unavailable", "message": "missing speed output"}}
            for r in results
        ]

    def simulate_turn(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Execute a full deterministic Showdown Champions turn (or multi-turn sequence)."""
        raw_in = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return self._showdown_runtime().simulate_turn(raw_in)

    def verify_candidate_batch(self, payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Replay-verify a batch of candidate foe sets against observed turn actions & outcomes in Showdown."""
        if not payloads:
            return []
        raw_in = json.dumps(payloads, ensure_ascii=False, separators=(",", ":"))
        return self._showdown_runtime().verify_batch(raw_in)

    def inspect_hydrated_state(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Inspect a hydrated Showdown Champions mid-battle state (for round-trip consistency verification)."""
        raw_in = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return self._showdown_runtime().inspect_hydrated(raw_in)

    def run_inference(self, payload: dict[str, Any]) -> Any:
        rt = self._runtime()
        return rt.run_inference(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    def max_hp(self, species: str, hp_sp: int) -> int:
        rt = self._runtime()
        if self.backend in ("showdown", "smogon"):
            return rt.max_hp(species, hp_sp)
        payload = {"name": species, "sps": {"hp": int(hp_sp)}, "moves": []}
        return int(json.loads(rt.ctx.eval(
            "JSON.stringify(buildPokemon(" + json.dumps(payload) + ", __CTX).maxHP)"
        )))

    def stat_hp_table(self, base_hp: int) -> list[int]:
        """Exact Champions Level-50 HP for SP 0..32 (Shedinja base_hp==1 -> 1)."""
        if base_hp == 1:
            return [1] * 33
        base_val = ((2 * base_hp + 31) // 2) + 60
        return [base_val + sp for sp in range(33)]

    def clear_caches(self) -> None:
        with self._cache_lock:
            self._calc_cache.clear()
            self._speed_cache.clear()


_DEFAULT_POOL: NcpEnginePool | None = None
_DEFAULT_LOCK = threading.Lock()


def get_ncp_pool() -> NcpEnginePool:
    global _DEFAULT_POOL
    with _DEFAULT_LOCK:
        if _DEFAULT_POOL is None:
            _DEFAULT_POOL = NcpEnginePool(backend="showdown")
        return _DEFAULT_POOL
