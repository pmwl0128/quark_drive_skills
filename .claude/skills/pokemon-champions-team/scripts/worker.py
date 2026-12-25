#!/usr/bin/env python
"""Persistent sibling workers for a team-skill SESSION (perf ①+④).

A team build runs several operators (validate / diagnose / matchup / tune / select), each of which
spawns sibling processes (dex / meta / ncp). Today every call is a fresh process: the dominant cost
is interpreter/data-load startup, paid ~once per call. A `session()` keeps each sibling resident and
routes all calls in the session to it, so that startup is paid once. Every sibling — including ncp,
now that its calc runs in-process via quickjs-ng (ncp-calc-api.py) — runs through the generic
`_serve.py` wrapper (its own Python CLI, just resident).

The team CLI opens a session around EVERY operator, not just the `session` batch op: a single
operator already makes many sibling calls internally, so one-shot dispatch paid that startup per
call (measured: `matchup --top-k 8` 18.1s -> 3.6s, byte-identical). Sessions therefore nest, and
only the outermost exit tears the workers down.

Safety: this is purely a performance path. The bridges call `run_*` only inside an active session and
ALWAYS fall back to a one-shot subprocess on any worker error, so results are identical and a worker
crash never breaks a query. Outside a session nothing here runs.

`WorkerError` means the WORKER failed — the pipe broke, it produced no line, the line was not a
valid envelope, or the CLI crashed without an exit code. A CLI that exits non-zero with a canonical
error object on stdout is NOT a worker failure: `run_python` returns its `(exit, stdout)` unchanged,
exactly like a one-shot subprocess would. Collapsing the two used to disable the key for the rest of
the session, so a single benign `bad_input` sent every later call in that session back to paying
process startup — the precise cost this module exists to remove.
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

_SERVE = Path(__file__).resolve().parent / "_serve.py"
_SKILLS_ROOT = Path(__file__).resolve().parents[2]
_TRUSTED_INPROC_KEYS = frozenset({"dex", "meta", "ncp", "ncp-speed"})

_lock = threading.Lock()
_inproc_exec_lock = threading.RLock()
_inproc_modules: dict[str, tuple[int, Any]] = {}
_active = False
_depth = 0                      # nesting depth; only the outermost session tears workers down
_workers: dict[str, "Worker"] = {}
_failed: set[str] = set()       # keys disabled for this session after a failure (use one-shot instead)


class WorkerError(RuntimeError):
    pass


class Worker:
    """One resident sibling process speaking NDJSON: {"argv","stdin"} -> {"ok","stdout","exit"}."""

    def __init__(self, spawn_argv: list[str]):
        try:
            self.proc = subprocess.Popen(
                spawn_argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                text=True, encoding="utf-8", bufsize=1,
            )
        except OSError as e:
            raise WorkerError(f"worker failed to start: {e}") from e
        self._lock = threading.Lock()       # one in-flight request per worker (serialize callers)

    def request(self, argv: list[str], stdin_text: str = "") -> tuple[int, str]:
        """`(exit code, stdout)` for one request, the same pair a one-shot subprocess would give.

        Raises `WorkerError` only when the worker itself failed (see the module docstring); a
        non-zero exit with a well-formed envelope is returned, not raised.
        """
        with self._lock:
            if self.proc.poll() is not None or not self.proc.stdin or not self.proc.stdout:
                raise WorkerError("worker exited")
            try:
                self.proc.stdin.write(json.dumps({"argv": argv, "stdin": stdin_text}, ensure_ascii=False) + "\n")
                self.proc.stdin.flush()
                line = self.proc.stdout.readline()
            except (BrokenPipeError, OSError, UnicodeError) as e:
                raise WorkerError(f"worker pipe broke: {e}") from e
            if not line:
                raise WorkerError("worker produced no output")
            try:
                resp = json.loads(line)
            except (json.JSONDecodeError, UnicodeError) as e:
                raise WorkerError(f"worker produced malformed JSON: {e}") from e
            if not isinstance(resp, dict):
                raise WorkerError("worker response must be a JSON object")
            if resp.get("ok") is not True:
                detail = resp.get("error")
                raise WorkerError(detail if isinstance(detail, str) and detail else "worker error")
            stdout = resp.get("stdout", "")
            if not isinstance(stdout, str):
                raise WorkerError("worker response stdout must be a string")
            exit_code = resp.get("exit")
            # bool is an int subclass, so it would slip through a bare isinstance check.
            if not isinstance(exit_code, int) or isinstance(exit_code, bool):
                raise WorkerError("worker response exit must be an integer")
            return exit_code, stdout

    def close(self) -> None:
        # Take the same lock `request` holds: `_shutdown` is a write on the very pipe an in-flight
        # request is mid-conversation on, and interleaving the two would corrupt the NDJSON stream
        # for a reader that is still waiting for its own reply line.
        with self._lock:
            # Ask a live worker to exit; for a dead one (e.g. crashed on import) skip straight to
            # closing the pipes so a broken-pipe finalizer can't surface later as an ignored OSError.
            if self.proc.poll() is None:
                try:
                    if self.proc.stdin:
                        self.proc.stdin.write(json.dumps({"argv": ["_shutdown"]}) + "\n")
                        self.proc.stdin.flush()
                    self.proc.wait(timeout=2)
                except Exception:                               # noqa: BLE001
                    self.proc.kill()
            for stream in (self.proc.stdin, self.proc.stdout):
                try:
                    if stream:
                        stream.close()
                except (OSError, ValueError):
                    pass


def session_active() -> bool:
    with _lock:
        return _active


class session:
    """Context manager: keep sibling workers resident for its duration, tear them down on exit.

    Re-entrant on purpose: the CLI opens one around every operator, and `session` (the batch op)
    opens its own inside that. Only the outermost exit tears the workers down — otherwise the inner
    block would close workers the outer scope still counts on and silently drop back to one-shot.
    """

    def __enter__(self) -> "session":
        global _active, _depth
        with _lock:
            _depth += 1
            _active = True
        return self

    def __exit__(self, *exc: Any) -> bool:
        global _active, _depth
        with _lock:
            _depth -= 1
            if _depth > 0:
                return False
            _active = False
            for w in _workers.values():
                w.close()
            _workers.clear()
            _failed.clear()
        return False


def _get(key: str, spawn_argv: list[str]) -> "Worker":
    with _lock:
        if key in _failed:
            raise WorkerError(f"{key} worker disabled for this session (earlier failure)")
        w = _workers.get(key)
        if w is None or w.proc.poll() is not None:
            # Close the dead one before dropping the reference: its stdin/stdout are still open
            # file objects, and letting the GC find them leaks a pair of handles per replacement.
            if w is not None:
                w.close()
            w = Worker(spawn_argv)
            _workers[key] = w
        return w


def _call(key: str, spawn_argv: list[str], argv: list[str],
          stdin_text: str) -> tuple[int, str]:
    """Send one request to the keyed worker.

    On a WORKER failure — never on a non-zero CLI exit — disable the key for the rest of the session
    (so we don't respawn a broken worker every call) and re-raise so the bridge falls back to a
    one-shot subprocess.
    """
    try:
        return _get(key, spawn_argv).request(argv, stdin_text)
    except WorkerError:
        with _lock:
            _failed.add(key)
        raise


def _exit_code_int(code: object) -> int:
    if code is None:
        return 0
    if isinstance(code, bool):
        return 1
    if isinstance(code, int):
        return code
    return 1


def _can_run_inproc(key: str, cli_path: Path) -> bool:
    if key not in _TRUSTED_INPROC_KEYS:
        return False
    if os.environ.get("CHAMP_DISABLE_INPROC_SIBLINGS", "").strip().lower() in ("1", "true", "yes", "on"):
        return False
    try:
        resolved = cli_path.resolve()
        resolved.relative_to(_SKILLS_ROOT)
        return resolved.is_file()
    except (OSError, ValueError):
        return False


def _run_inproc(key: str, cli_path: Path, argv: list[str], stdin_text: str) -> tuple[int, str] | None:
    """Execute a trusted sibling CLI (`dex`/`meta`/`ncp`/`ncp-speed`) directly in-process on its
    owning thread, avoiding child Python startup (~350-550ms x 4) and OS pipe serialization.
    Returns `None` if called from a different thread than the one that initialized the module so
    thread-bound SQLite / quickjs handles never cross threads (falls back to subprocess `Worker`).
    """
    tid = threading.get_ident()
    resolved = cli_path.resolve()
    cache_key = str(resolved)
    with _inproc_exec_lock:
        cached = _inproc_modules.get(cache_key)
        if cached is not None and cached[0] != tid:
            return None
        if cached is None:
            cli_dir = str(resolved.parent)
            if cli_dir not in sys.path:
                sys.path.insert(0, cli_dir)
            mod_name = f"_inproc_sibling_{key.replace('-', '_')}"
            spec = importlib.util.spec_from_file_location(mod_name, str(resolved))
            if spec is None or spec.loader is None:
                raise WorkerError(f"cannot load sibling CLI {resolved}")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            try:
                spec.loader.exec_module(mod)
            except BaseException as exc:
                sys.modules.pop(mod_name, None)
                raise WorkerError(f"sibling CLI {key} failed on import: {exc}") from exc
            _inproc_modules[cache_key] = (tid, mod)
        else:
            mod = cached[1]

        buf = io.StringIO()
        old_argv, old_stdin = sys.argv, sys.stdin
        sys.argv = [str(resolved), *argv]
        sys.stdin = io.StringIO(stdin_text or "")
        try:
            with redirect_stdout(buf):
                rc = mod.main()
            code = _exit_code_int(rc)
        except SystemExit as exc:
            code = _exit_code_int(exc.code)
        except Exception as exc:  # noqa: BLE001
            raise WorkerError(str(exc)) from exc
        finally:
            sys.argv, sys.stdin = old_argv, old_stdin
            for i18n_mod_name in ("dex_i18n", "meta_i18n"):
                i18n_mod = sys.modules.get(i18n_mod_name)
                reset_fn = getattr(i18n_mod, "set_lang", None)
                if callable(reset_fn):
                    try:
                        reset_fn(None)
                    except Exception:
                        pass
        return code, buf.getvalue()


def run_python(key: str, cli_path: Path | str, argv: list[str],
               stdin_text: str = "") -> tuple[int, str]:
    """Run a Python sibling CLI via in-process module reuse (for trusted sibling skills on the
    owning thread) or its resident `_serve.py` worker subprocess.

    Returns `(exit code, stdout)` — the same pair the one-shot subprocess path produces, so a caller
    handles both identically. Raises `WorkerError` only if the worker failed.
    """
    p = Path(cli_path)
    if key not in _failed and _can_run_inproc(key, p):
        try:
            inproc_res = _run_inproc(key, p, argv, stdin_text)
            if inproc_res is not None:
                return inproc_res
        except WorkerError:
            with _lock:
                _failed.add(key)
            raise
    return _call(key, [sys.executable, str(_SERVE), str(cli_path)], argv, stdin_text)
