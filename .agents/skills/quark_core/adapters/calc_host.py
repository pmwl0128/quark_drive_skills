"""Thread-local quickjs-ng host primitives and authoritative read-only NCP calc pool.

Python-side quickjs-ng hosting follows the ``NcpEnginePool`` model.
  - thread-local isolated ``quickjs.Context`` instances (never shared across threads);
  - thread-safe bounded LRU caches keyed by canonical JSON payloads;
  - authoritative read-only NCP runtime loading the sibling ``ncp-damage-calculator/scripts``
    directly without mutating ``sys.path`` or depending on private ``replay`` / Bridge code;
  - explicit engine identity and raw-source ``ncp_calc_digest`` matching Web ``__ENGINE_DIGEST__``;
  - fail-closed availability errors (never silently substitutes another calculation engine).
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Generic, TypeVar

from ..calc_contract import ENGINE_NCP, stat_hp_table, stat_other_table

try:
    import quickjs  # type: ignore[import-not-found]
    QUICKJS_AVAILABLE = True
except Exception:  # noqa: BLE001 — optional runtime dependency; callers handle CalcHostUnavailable
    quickjs = None  # type: ignore[assignment]
    QUICKJS_AVAILABLE = False

T = TypeVar("T")

# COLUMN-0 (top-level) const/let -> var, replicating Node vm's cross-script shared lexical scope.
_TOPLEVEL_LEXICAL = re.compile(r"(?m)^(const|let)(\s)")

_BOOTSTRAP = r"""
globalThis.__dirname = __SCRIPTS__;
globalThis.__filename = __SCRIPTS__ + '/ncp-calc-api.js';
if (typeof console === 'undefined') { globalThis.console = {}; }
['log','error','warn','info','debug'].forEach(function(k){ if(!console[k]) console[k]=function(){}; });
globalThis.module = { exports: {} };
var __MODULE_SENTINEL = {};
globalThis.process = { argv: [], stdout: { write: function(){} }, stderr: { write: function(){} },
                       exit: function(){}, stdin: 0 };
globalThis.require = function(name){
  if (name === 'fs') return { readFileSync: function(p, enc){ return __read_file(String(p)); } };
  if (name === 'path') return {
    join: function(){ return Array.prototype.slice.call(arguments).join('/'); },
    resolve: function(){ return Array.prototype.slice.call(arguments).join('/'); } };
  if (name === 'vm') return {
    createContext: function(o){
      if (o) { for (var k in o) { try { globalThis[k] = o[k]; } catch(e){} } }
      globalThis.window = globalThis;
      return globalThis;
    },
    runInContext: function(code, ctx, opts){ return (0, eval)(code); } };
  if (name === 'readline') return { createInterface: function(){ return { on: function(){}, close: function(){} }; } };
  if (name.indexOf('ncp-calc-api') !== -1) return globalThis.__calc_exports || globalThis.module.exports;
  throw new Error('stub require: unknown module ' + name);
};
globalThis.require.main = __MODULE_SENTINEL;
"""

_CALC_ENTRY = r"""
globalThis.__CTX = loadCalculator();
globalThis.__run_main = function(command, inputJson, kind){
  var input;
  try {
    input = JSON.parse(inputJson);
    var k = (kind === '' || kind == null) ? undefined : kind;
    var output = runCommand(command, input, globalThis.__CTX, k);
    var exit = (output && !Array.isArray(output) && output.ok === false) ? 1 : 0;
    return JSON.stringify({ output: output, exit: exit });
  } catch (e) {
    var msg = String(e && e.message || e);
    return JSON.stringify({ output: errorObj(msg, undefined, queryOf(input, msg)), exit: 1 });
  }
};
globalThis.__schema_json = function(){ return JSON.stringify(SCHEMA); };
"""

_SPEED_ENTRY = r"""
globalThis.__run_speed_main = function(command, inputJson){
  var input;
  try {
    input = inputJson.trim() ? JSON.parse(inputJson) : {};
    var ctx = globalThis.__CTX;
    var S = globalThis.__speed_exports;
    var output;
    if (command === 'resolve') output = S.resolveNames(input, ctx);
    else if (command === 'compare') output = S.compareSpeed(input, ctx);
    else if (command === 'batch') output = input.map(function(i, idx){
        try { return S.speedOne(i, ctx); }
        catch(e){ return globalThis.__calc_exports.errorObj(String(e && e.message || e), idx, i && i.name); } });
    else if (command === 'table') output = S.speedTable(input, ctx);
    else output = S.speedOne(input, ctx);
    return JSON.stringify({ output: output, exit: 0 });
  } catch (e) {
    var msg = String(e && e.message || e);
    var q = (input && !Array.isArray(input)) ? input.name : undefined;
    return JSON.stringify({ output: globalThis.__calc_exports.errorObj(msg, undefined, q), exit: 1 });
  }
};
globalThis.__speed_schema_json = function(){ return JSON.stringify(globalThis.__speed_exports.SPEED_SCHEMA); };
"""


class CalcHostUnavailable(RuntimeError):
    """Raised when quickjs-ng or required vendored NCP scripts cannot be loaded."""


def _match_node_vm_scope(code: str) -> str:
    return _TOPLEVEL_LEXICAL.sub(r"var\2", code)


def _read_js(path: Path, *, vm_scope: bool = False) -> str:
    code = path.read_bytes().decode("utf-8", errors="replace")
    return _match_node_vm_scope(code) if vm_scope else code


def _wrap_speed_module(src: str) -> str:
    if src.startswith("#!"):
        src = src.split("\n", 1)[1]
    return (
        "globalThis.__speed_mod = { exports: {} };\n"
        "(function(module, exports, require, __dirname, __filename){\n"
        + src
        + "\n; module.exports.speedOne = speedOne; module.exports.compareSpeed = compareSpeed;"
        " module.exports.speedTable = speedTable; module.exports.resolveNames = resolveNames;"
        " module.exports.SPEED_SCHEMA = SCHEMA;\n"
        "})(globalThis.__speed_mod, globalThis.__speed_mod.exports, globalThis.require,"
        " globalThis.__dirname, globalThis.__filename);\n"
        "globalThis.__speed_exports = globalThis.__speed_mod.exports;\n"
    )


def default_skills_root() -> Path:
    """Resolve the sibling skills root containing ``quark_core`` and the four public skills."""
    return Path(__file__).resolve().parents[2]


def ncp_calc_digest(ncp_scripts_dir: Path | None = None) -> str:
    """SHA-256 over vendored NCP JS sources (``script_res/*.js`` + calc/speedline wrappers).

    Byte-matches ``frontend/bridge/pcui/capabilities.calc_engine_digest()`` and the SPA's
    build-time ``__ENGINE_DIGEST__`` (newline-normalized raw bytes, ``name\\0bytes\\0``).
    """
    scripts = (ncp_scripts_dir or (default_skills_root() / "ncp-damage-calculator" / "scripts")).resolve()
    script_res = scripts / "script_res"
    wrappers = [scripts / "ncp-calc-api.js", scripts / "ncp-speedline-api.js"]
    if not script_res.is_dir():
        raise CalcHostUnavailable(f"missing NCP script_res directory: {script_res}")
    for w in wrappers:
        if not w.is_file():
            raise CalcHostUnavailable(f"missing NCP wrapper script: {w}")
    entries = sorted(list(script_res.glob("*.js")) + wrappers, key=lambda p: p.name)
    h = hashlib.sha256()
    for p in entries:
        h.update(p.name.encode("utf-8"))
        h.update(b"\0")
        h.update(p.read_bytes().replace(b"\r\n", b"\n"))
        h.update(b"\0")
    return h.hexdigest()


class BoundedLruCache(Generic[T]):
    """Thread-safe bounded LRU cache keyed by canonical JSON strings."""

    def __init__(self, max_size: int) -> None:
        self._max_size = max(1, int(max_size))
        self._data: OrderedDict[str, T] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> tuple[bool, T | None]:
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
                return True, self._data[key]
            return False, None

    def put(self, key: str, value: T) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self._max_size:
                self._data.popitem(last=False)

    def put_many(self, pairs: list[tuple[str, T]]) -> None:
        if not pairs:
            return
        with self._lock:
            for key, value in pairs:
                self._data[key] = value
                self._data.move_to_end(key)
            while len(self._data) > self._max_size:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


class ThreadLocalRuntimeSlot(Generic[T]):
    """Thread-isolated lazy runtime slot (one quickjs-ng context per OS thread)."""

    def __init__(self, factory: Callable[[], T]) -> None:
        self._factory = factory
        self._local = threading.local()

    def get(self) -> T:
        rt = getattr(self._local, "runtime", None)
        if rt is None:
            rt = self._factory()
            self._local.runtime = rt
        return rt


class _NcpThreadRuntime:
    """One thread-local quickjs-ng context hosting vendored NCP calc + speedline + inference_core."""

    def __init__(
        self,
        *,
        scripts_dir: Path,
        with_speed: bool = True,
        with_inference: bool = True,
    ) -> None:
        if not QUICKJS_AVAILABLE or quickjs is None:
            raise CalcHostUnavailable("quickjs-ng is not installed")
        self._scripts_dir = scripts_dir.resolve()
        calc_api = self._scripts_dir / "ncp-calc-api.js"
        speed_api = self._scripts_dir / "ncp-speedline-api.js"
        inf_core = self._scripts_dir / "inference_core.bundle.js"
        if not calc_api.is_file():
            raise CalcHostUnavailable(f"missing NCP calc wrapper: {calc_api}")

        self.ctx = quickjs.Context()
        self.ctx.add_callable("__read_file", self._read_file)
        self.ctx.eval(_BOOTSTRAP.replace("__SCRIPTS__", json.dumps(str(self._scripts_dir).replace("\\", "/"))))
        self.ctx.eval(_read_js(calc_api))
        self.ctx.eval(_CALC_ENTRY)
        self._run_main = self.ctx.get("__run_main")
        self._run_speed_main = None
        self._run_inference = None
        if with_speed:
            if not speed_api.is_file():
                raise CalcHostUnavailable(f"missing NCP speedline wrapper: {speed_api}")
            self.ctx.eval("globalThis.__calc_exports = module.exports;")
            self.ctx.eval(_wrap_speed_module(_read_js(speed_api)))
            self.ctx.eval(_SPEED_ENTRY)
            self._run_speed_main = self.ctx.get("__run_speed_main")
        if with_inference:
            if not inf_core.is_file():
                raise CalcHostUnavailable(f"missing inference_core bundle: {inf_core}")
            self.ctx.eval(_read_js(inf_core))
            self.ctx.eval(
                "globalThis.__run_inference = function(raw) { "
                "return JSON.stringify(QuarkInferenceCore.runModel(JSON.parse(raw))); };"
            )
            self._run_inference = self.ctx.get("__run_inference")

    def _read_file(self, path: str) -> str:
        p = Path(path)
        if not p.is_absolute():
            p = self._scripts_dir / path
        return _read_js(p, vm_scope=True)

    def run_calc(self, command: str, payload_json: str, kind: str = "") -> dict[str, Any]:
        return json.loads(self._run_main(command, payload_json, kind or ""))

    def run_speed(self, command: str, payload_json: str) -> dict[str, Any]:
        if self._run_speed_main is None:
            raise CalcHostUnavailable("NCP speedline runtime was not enabled")
        return json.loads(self._run_speed_main(command, payload_json))

    def run_inference(self, payload_json: str) -> Any:
        if self._run_inference is None:
            raise CalcHostUnavailable("inference_core runtime was not enabled")
        return json.loads(self._run_inference(payload_json))

    def max_hp(self, species: str, hp_sp: int) -> int:
        payload = {"name": species, "sps": {"hp": int(hp_sp)}, "moves": []}
        return int(json.loads(self.ctx.eval(
            "JSON.stringify(buildPokemon(" + json.dumps(payload) + ", __CTX).maxHP)"
        )))


class NcpCalcPool:
    """Thread-local resident authoritative NCP quickjs-ng pool (zero replay/Showdown dependency)."""

    def __init__(
        self,
        *,
        skills_root: Path | None = None,
        ncp_scripts_dir: Path | None = None,
        with_speed: bool = True,
        with_inference: bool = True,
        calc_cache_size: int = 8192,
        speed_cache_size: int = 4096,
    ) -> None:
        base_skills = (skills_root or default_skills_root()).resolve()
        self._scripts_dir = (
            ncp_scripts_dir.resolve()
            if ncp_scripts_dir is not None
            else (base_skills / "ncp-damage-calculator" / "scripts").resolve()
        )
        self._with_speed = bool(with_speed)
        self._with_inference = bool(with_inference)
        self._slot: ThreadLocalRuntimeSlot[_NcpThreadRuntime] = ThreadLocalRuntimeSlot(
            lambda: _NcpThreadRuntime(
                scripts_dir=self._scripts_dir,
                with_speed=self._with_speed,
                with_inference=self._with_inference,
            )
        )
        self._calc_cache: BoundedLruCache[dict[str, Any]] = BoundedLruCache(calc_cache_size)
        self._speed_cache: BoundedLruCache[dict[str, Any]] = BoundedLruCache(speed_cache_size)
        self._digest: str | None = None

    @property
    def scripts_dir(self) -> Path:
        return self._scripts_dir

    def engine_digest(self) -> str:
        if self._digest is None:
            self._digest = ncp_calc_digest(self._scripts_dir)
        return self._digest

    def engine_identity(self) -> dict[str, Any]:
        return {
            "engine": ENGINE_NCP,
            "digest": self.engine_digest(),
            "digestScope": "ncp_calc_scripts",
        }

    def calc_one(self, payload: dict[str, Any]) -> dict[str, Any]:
        key = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        hit, val = self._calc_cache.get(key)
        if hit and val is not None:
            return val
        out = self._slot.get().run_calc("one", key)["output"]
        self._calc_cache.put(key, out)
        return out

    def calc_batch(self, payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not payloads:
            return []
        results: list[dict[str, Any] | None] = [None] * len(payloads)
        misses: list[tuple[int, str, dict[str, Any]]] = []
        for idx, payload in enumerate(payloads):
            key = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            hit, val = self._calc_cache.get(key)
            if hit and val is not None:
                results[idx] = val
            else:
                misses.append((idx, key, payload))
        if misses:
            raw_in = json.dumps([m[2] for m in misses], ensure_ascii=False, separators=(",", ":"))
            computed = self._slot.get().run_calc("batch", raw_in)["output"]
            to_store: list[tuple[str, dict[str, Any]]] = []
            for (idx, key, _), out in zip(misses, computed):
                results[idx] = out
                if isinstance(out, dict):
                    to_store.append((key, out))
            self._calc_cache.put_many(to_store)
        return [
            r if isinstance(r, dict) else {"error": "missing ncp calc output"}
            for r in results
        ]

    def speed_one(self, payload: dict[str, Any]) -> dict[str, Any]:
        # Pass payload verbatim to `speedOne` so omitted `sps` keeps `ncp-speedline-api.js`'s
        # canonical default (`sp: 32`) and short-key `sps: {"sp": 32}` is never shadowed by `spe: 0`.
        key = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        hit, val = self._speed_cache.get(key)
        if hit and val is not None:
            return val
        out = self._slot.get().run_speed("one", key)["output"]
        self._speed_cache.put(key, out)
        return out

    def speed_batch(self, payloads: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not payloads:
            return []
        results: list[dict[str, Any] | None] = [None] * len(payloads)
        misses: list[tuple[int, str, dict[str, Any]]] = []
        for idx, raw in enumerate(payloads):
            key = json.dumps(raw, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            hit, val = self._speed_cache.get(key)
            if hit and val is not None:
                results[idx] = val
            else:
                misses.append((idx, key, raw))
        if misses:
            raw_in = json.dumps([m[2] for m in misses], ensure_ascii=False, separators=(",", ":"))
            computed = self._slot.get().run_speed("batch", raw_in)["output"]
            to_store: list[tuple[str, dict[str, Any]]] = []
            for (idx, key, _), out in zip(misses, computed):
                results[idx] = out
                if isinstance(out, dict):
                    to_store.append((key, out))
            self._speed_cache.put_many(to_store)
        return [
            r if isinstance(r, dict) else {"error": "missing ncp speed output"}
            for r in results
        ]

    def run_inference(self, payload: dict[str, Any]) -> Any:
        return self._slot.get().run_inference(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    def max_hp(self, species: str, hp_sp: int) -> int:
        return self._slot.get().max_hp(species, hp_sp)

    def stat_hp_table(self, base_hp: int) -> list[int]:
        return stat_hp_table(base_hp)

    def stat_other_table(self, base_stat: int, nature_mult: float = 1.0) -> list[int]:
        return stat_other_table(base_stat, nature_mult)

    def clear_caches(self) -> None:
        self._calc_cache.clear()
        self._speed_cache.clear()


__all__ = (
    "BoundedLruCache",
    "CalcHostUnavailable",
    "NcpCalcPool",
    "QUICKJS_AVAILABLE",
    "ThreadLocalRuntimeSlot",
    "default_skills_root",
    "ncp_calc_digest",
)
