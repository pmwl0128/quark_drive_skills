"""Generic resident NDJSON worker: load ONE skill CLI as a module, then answer
`{"argv": [...], "stdin": "..."}` request lines with `{"ok", "stdout", "stderr", "exit"}` —
the module-level initialization (dex SQLite connection, quickjs engine, meta caches)
happens once instead of per call.

Runs as `python _serve.py <path-to-cli.py>`. Protocol invariant: exactly one response
line per request line, errors included — the parent falls back to a one-shot subprocess
on anything unparseable and restarts this worker.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import traceback
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from pathlib import Path

_TRANSIENT_SQLITE_SUFFIXES = ("-wal", "-shm", "-journal")
_STDERR_CAP = 4096


def _skills_root_for(cli_path: Path) -> Path | None:
    try:
        # <skills_root>/<skill>/scripts/<cli>.py
        cand = cli_path.resolve().parents[2]
        if (cand / "pokemon-champions-meta").is_dir():
            return cand
    except (IndexError, OSError):
        pass
    return None


def _scan_dir_entries(
    directory: Path,
    suffixes: tuple[str, ...],
    label_prefix: str,
    out: list[str],
) -> None:
    if not directory.is_dir():
        out.append(f"{label_prefix}:missing")
        return
    try:
        entries = sorted(directory.iterdir(), key=lambda p: p.name)
    except OSError:
        out.append(f"{label_prefix}:unreadable")
        return
    for p in entries:
        if not p.is_file() or p.name.endswith(_TRANSIENT_SQLITE_SUFFIXES):
            continue
        if p.suffix not in suffixes:
            continue
        try:
            st = p.stat()
            out.append(f"{label_prefix}/{p.name}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            out.append(f"{label_prefix}/{p.name}:missing")


def _data_generation(cli_path: Path) -> str:
    """Fast stat-only fingerprint across every mutable data/engine tree a resident skill CLI or
    its child sibling workers can cache, including env-var directory overrides.

    Excludes transient SQLite WAL sidecars (`-wal`, `-shm`, `-journal`) so reads never trigger
    false generation churn.
    """
    root = _skills_root_for(cli_path)
    if root is None:
        return ""
    parts: list[str] = []
    _scan_dir_entries(root / "pokemon-champions-meta" / "data", (".json",), "meta", parts)
    _scan_dir_entries(root / "pokemon-champions-dex" / "data", (".sqlite", ".json"), "dex", parts)

    team_data_root = root / "pokemon-champions-team" / "data"
    teams_dir = Path(os.environ["CHAMP_TEAM_DATA"]) if os.environ.get("CHAMP_TEAM_DATA") else (team_data_root / "teams")
    oppcache_dir = Path(os.environ["CHAMP_OPPCACHE"]) if os.environ.get("CHAMP_OPPCACHE") else (team_data_root / "opponent_cache")
    topmeta_dir = Path(os.environ["CHAMP_TOPMETA"]) if os.environ.get("CHAMP_TOPMETA") else (team_data_root / "top_meta")
    fallback_dir = team_data_root / "fallback_frames"

    _scan_dir_entries(teams_dir, (".json", ".jsonl"), "teams", parts)
    _scan_dir_entries(oppcache_dir, (".json",), "oppcache", parts)
    _scan_dir_entries(topmeta_dir, (".json",), "topmeta", parts)
    _scan_dir_entries(fallback_dir, (".json",), "fallback_frames", parts)

    ncp_scripts = root / "ncp-damage-calculator" / "scripts"
    _scan_dir_entries(ncp_scripts, (".js",), "ncp", parts)
    _scan_dir_entries(ncp_scripts / "script_res", (".js",), "ncp_res", parts)
    return "|".join(parts)


def _reset_request_state() -> None:
    """Reset process-global request state between resident invocations so language or output
    options never bleed across requests."""
    for mod_name in ("team_i18n", "dex_i18n", "meta_i18n"):
        mod = sys.modules.get(mod_name)
        set_lang = getattr(mod, "set_lang", None)
        if callable(set_lang):
            try:
                set_lang(None)
            except Exception:
                pass
    team_output = sys.modules.get("team_output")
    ctx_var = getattr(team_output, "_output", None)
    if ctx_var is not None and hasattr(ctx_var, "set"):
        try:
            ctx_var.set(None)
        except Exception:
            pass


def load_cli(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    # CLI scripts insert their own script dir on sys.path implicitly when run directly;
    # replicate so their sibling imports (dex_i18n, meta_i18n, ncp_engine...) resolve.
    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    spec.loader.exec_module(module)          # __name__ != "__main__": main() does not run
    if not hasattr(module, "main"):
        raise SystemExit(f"{path} has no main()")
    return module


def serve(cli_path: Path) -> int:
    # Processes hosted inside `_serve.py` ARE the daemon's worker lane; never call back to daemon.json.
    os.environ["PCUI_DISABLE_LOCAL_REUSE"] = "1"
    # Capture data generation BEFORE loading the CLI module so a refresh occurring during
    # `load_cli()` cannot leave mixed-generation module-level constants/caches in memory (#06).
    pre_load_gen = _data_generation(cli_path)
    module = load_cli(cli_path)
    startup_gen = _data_generation(cli_path)
    if pre_load_gen and startup_gen != pre_load_gen:
        return 0
    is_team_cli = cli_path.name == "team.py"
    stdin = sys.stdin
    real_stdout = sys.stdout
    team_worker_mod = sys.modules.get("worker") if is_team_cli else None

    with ExitStack() as stack:
        # For resident `team.py` workers, keep an outer sibling session alive across requests
        # so dex/meta/ncp child processes are reused; ExitStack guarantees clean teardown on exit.
        if is_team_cli and team_worker_mod is not None and hasattr(team_worker_mod, "session"):
            stack.enter_context(team_worker_mod.session())

        for line in stdin:
            line = line.strip()
            if not line:
                continue
            should_exit = False
            try:
                req = json.loads(line)
                if isinstance(req, dict) and req.get("shutdown"):
                    break
                check_gen = bool(startup_gen and (is_team_cli or req.get("check_generation", True)))
                if check_gen and _data_generation(cli_path) != startup_gen:
                    resp = {
                        "ok": False,
                        "stdout": "",
                        "stderr": "",
                        "exit": -2,
                        "worker_error": "data_generation_changed",
                    }
                    real_stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                    real_stdout.flush()
                    break
                _reset_request_state()
                argv = [str(a) for a in req.get("argv", [])]
                sys.argv = [str(cli_path), *argv]
                sys.stdin = io.StringIO(req.get("stdin") or "")
                buf = io.StringIO()
                err_buf = io.StringIO()
                code = 0
                try:
                    with redirect_stdout(buf), redirect_stderr(err_buf):
                        rc = module.main()
                        code = int(rc) if rc is not None else 0
                except SystemExit as e:            # argparse errors etc.
                    code = int(e.code) if isinstance(e.code, int) else (0 if e.code is None else 1)
                # Re-verify data generation AFTER execution before delivering the result (#06)
                # so an in-flight data refresh never returns a mixed-generation payload.
                if check_gen and _data_generation(cli_path) != startup_gen:
                    resp = {
                        "ok": False,
                        "stdout": "",
                        "stderr": "",
                        "exit": -2,
                        "worker_error": "data_generation_changed",
                    }
                    should_exit = True
                else:
                    resp = {
                        "ok": code == 0,
                        "stdout": buf.getvalue(),
                        "stderr": err_buf.getvalue()[:_STDERR_CAP],
                        "exit": code,
                    }
                    if is_team_cli and team_worker_mod is not None:
                        failed_keys = getattr(team_worker_mod, "_failed", None)
                        if failed_keys:
                            resp["worker_degraded"] = True
                            should_exit = True
            except Exception:                      # worker-side fault: report, parent may restart
                resp = {"ok": False, "stdout": "", "stderr": "", "exit": -1,
                        "worker_error": traceback.format_exc(limit=5)}
            finally:
                sys.stdin = stdin
                _reset_request_state()
            real_stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            real_stdout.flush()
            if should_exit:
                break
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
        sys.stdin.reconfigure(encoding="utf-8")
    raise SystemExit(serve(Path(sys.argv[1]).resolve()))
