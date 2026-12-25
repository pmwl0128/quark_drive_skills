"""Resident worker pool over `_serve.py` processes, with one-shot subprocess fallback.

One worker per query CLI (dex/meta/calc/speedline). Requests are serialized per worker
(these CLIs answer in milliseconds once resident; parallelism across skills still holds).
Any protocol fault kills + lazily restarts the worker and serves THIS request through
`runner.run_cli`, so results never depend on worker health (frontend/design.md §4.1).

`team` defaults to the one-shot subprocess path (`PCUI_TEAM_WORKER_POOL=0`) as the stable
control and rollback lane. Opting into `PCUI_TEAM_WORKER_POOL=1` (or `team_worker_pool=True`)
routes strictly whitelisted read-only `team` calls through a bounded resident pool sharing
the `ONESHOT_LIMIT` concurrency budget, with:
- single shared deadline across queue wait, spawn, stdin write, execution, and fallback;
- race-free process-tree reclamation on timeout/kill (timer never closes live parent streams);
- per-request state isolation, data-generation freshness recycling, and error parity with one-shot.
"""
from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import runner
from .paths import CLIS, WORKER_CLIS, python_script_cmd, skill_cwd

_SERVE = Path(__file__).with_name("_serve.py")

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_TEAM_POOL_DISALLOWED_FLAGS = frozenset({"--out", "-o"})

# Strict read-only allowlists for resident `team` pooling (deny-by-default).
# Any network, OCR, file-writing (`--out`, `bring-sheet`), private replay (`lead-probe`),
# or cache-writing (`landscape` without `--no-cache`) invocation stays on one-shot.
_TEAM_POOL_READONLY_OPS = frozenset({
    "parse",
    "validate",
    "diagnose",
    "matchup",
    "select",
    "repset",
    "observed",
    "search",
    "show",
    "oppmatrix",
    "topmeta",
    "frame",
    "slate-evaluate",
    "fill",
    "tune",
    "replace",
    "vocab",
    "schema",
    "review",
    "try",
    "type-matchup",
    "rules-facts",
    "speed-ladder",
    "counters",
    "ko-scan",
    "scenario",
    "threshold",
    "field-buckets",
})

# Exact `(group, subcommand) -> canonical_op` table mirroring `team.py::_GROUP_SUBCOMMANDS`
# for read-only subcommands ONLY (intentionally omits `import *`, `inspect bring-sheet`,
# and `sim lead-probe`).
_TEAM_POOL_GROUP_READONLY: dict[tuple[str, str], str] = {
    ("ground", "frame"): "frame",
    ("ground", "repset"): "repset",
    ("ground", "observed"): "observed",
    ("ground", "landscape"): "landscape",
    ("ground", "counters"): "counters",
    ("ground", "ko-scan"): "ko-scan",
    ("ground", "oppmatrix"): "oppmatrix",
    ("inspect", "validate"): "validate",
    ("inspect", "diagnose"): "diagnose",
    ("inspect", "review"): "review",
    ("inspect", "try"): "try",
    ("inspect", "slate-evaluate"): "slate-evaluate",
    ("inspect", "fill"): "fill",
    ("inspect", "replace"): "replace",
    ("inspect", "type-matchup"): "type-matchup",
    ("inspect", "rules-facts"): "rules-facts",
    ("sim", "matchup"): "matchup",
    ("sim", "select"): "select",
    ("sim", "scenario"): "scenario",
    ("sim", "threshold"): "threshold",
    ("tune", "speed-ladder"): "speed-ladder",
    ("library", "search"): "search",
    ("library", "show"): "show",
    ("library", "topmeta"): "topmeta",
    ("library", "field-buckets"): "field-buckets",
}

_SESSION_READONLY_ALIASES: dict[str, str] = {
    f"{grp} {sub}": canon
    for (grp, sub), canon in _TEAM_POOL_GROUP_READONLY.items()
}


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in _TRUTHY


def _spawn_serve_proc(cli_id: str) -> subprocess.Popen:
    kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "text": True,
        "encoding": "utf-8",
        "bufsize": 1,
        "cwd": skill_cwd(),
        "env": {**os.environ, "PCUI_DISABLE_LOCAL_REUSE": "1"},
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(python_script_cmd(_SERVE, str(CLIS[cli_id])), **kwargs)


def _close_proc_pipes(proc: subprocess.Popen | None) -> None:
    """Close parent-side pipe wrappers. MUST only be called by the thread holding the worker/slot
    lock (never from an asynchronous timer thread while another thread is inside `readline()`)."""
    if proc is None:
        return
    for stream in (proc.stdin, proc.stdout):
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def _terminate_process_tree_only(proc: subprocess.Popen | None) -> None:
    """Forcibly terminate `proc` and all of its descendants WITHOUT closing Python pipe objects.

    Safe to call from a timeout timer or `shutdown()` while another thread is blocked on
    `proc.stdout.readline()`: once the OS closes the child's write end, `readline()` wakes
    immediately with EOF instead of crashing on a concurrent `close()` race.
    """
    if proc is None:
        return
    pid = int(proc.pid)
    if sys.platform == "win32":
        if proc.poll() is None:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                try:
                    proc.kill()
                except OSError:
                    pass
    else:
        # `start_new_session=True` makes `pgid == pid`. Signal the process group EVEN if the
        # leader already exited (`proc.poll() is not None`) so surviving sibling children are
        # never left orphaned.
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass


def _kill_process_tree(proc: subprocess.Popen | None) -> None:
    """Forcibly terminate `proc`'s entire process tree, reap it, and close parent-side pipes.
    MUST only be called while holding the owning worker/slot lock."""
    if proc is None:
        return
    try:
        _terminate_process_tree_only(proc)
        try:
            proc.wait(timeout=2)
        except Exception:
            pass
    finally:
        _close_proc_pipes(proc)


def _close_gracefully(proc: subprocess.Popen | None, grace: float = 1.5) -> None:
    """Ask a resident `_serve.py` worker to shut down cleanly (so its own sibling session tears
    down cleanly); escalate to `_kill_process_tree` if it does not exit within `grace`."""
    if proc is None:
        return
    if proc.poll() is None:
        try:
            if proc.stdin is not None:
                proc.stdin.write('{"shutdown":true}\n')
                proc.stdin.flush()
                proc.stdin.close()
            proc.wait(timeout=grace)
        except Exception:
            _kill_process_tree(proc)
            return
    if sys.platform != "win32":
        # Clean up any straggler left in the session process group after leader exit.
        try:
            os.killpg(int(proc.pid), signal.SIGKILL)
        except OSError:
            pass
    _close_proc_pipes(proc)


def _process_rss_bytes(pid: int) -> int:
    """Best-effort resident set size (bytes) for a single live PID using stdlib only."""
    if pid <= 0:
        return 0
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            k32 = ctypes.windll.kernel32
            psapi = ctypes.windll.psapi
            handle = k32.OpenProcess(0x0400 | 0x0010, False, int(pid))
            if not handle:
                return 0
            try:
                counters = _PROCESS_MEMORY_COUNTERS()
                counters.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
                if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                    return int(counters.WorkingSetSize)
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return 0
        return 0
    try:
        statm = Path(f"/proc/{int(pid)}/statm").read_text(encoding="utf-8").split()
        if len(statm) >= 2:
            return int(statm[1]) * os.sysconf("SC_PAGE_SIZE")
    except Exception:
        return 0
    return 0


def _descendant_pids(root_pid: int) -> list[int]:
    """Best-effort list of `root_pid` plus all live descendant PIDs (stdlib only)."""
    if root_pid <= 0:
        return []
    children_map: dict[int, list[int]] = {}
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class _PROCESSENTRY32W(ctypes.Structure):
                _fields_ = [
                    ("dwSize", wintypes.DWORD),
                    ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260),
                ]

            k32 = ctypes.windll.kernel32
            snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
            if snap and snap != wintypes.HANDLE(-1).value:
                try:
                    entry = _PROCESSENTRY32W()
                    entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
                    if k32.Process32FirstW(snap, ctypes.byref(entry)):
                        while True:
                            children_map.setdefault(int(entry.th32ParentProcessID), []).append(int(entry.th32ProcessID))
                            if not k32.Process32NextW(snap, ctypes.byref(entry)):
                                break
                finally:
                    k32.CloseHandle(snap)
        except Exception:
            return [root_pid]
    else:
        proc_root = Path("/proc")
        if proc_root.is_dir():
            for entry in proc_root.iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    stat_txt = (entry / "stat").read_text(encoding="utf-8")
                    rparen = stat_txt.rfind(")")
                    if rparen == -1:
                        continue
                    fields = stat_txt[rparen + 2:].split()
                    if len(fields) >= 2:
                        ppid = int(fields[1])
                        children_map.setdefault(ppid, []).append(int(entry.name))
                except (OSError, ValueError):
                    continue

    seen: list[int] = []
    visited: set[int] = set()
    stack = [int(root_pid)]
    while stack:
        cur = stack.pop()
        if cur in visited:
            continue
        visited.add(cur)
        seen.append(cur)
        for child in children_map.get(cur, ()):
            if child not in visited:
                stack.append(child)
    return seen


def _process_tree_rss_bytes(root_pid: int) -> tuple[int, int]:
    """Return `(tree_rss_bytes, parent_rss_bytes)` for `root_pid` and its descendants."""
    parent_rss = _process_rss_bytes(root_pid)
    total = parent_rss
    for pid in _descendant_pids(root_pid):
        if pid != root_pid:
            total += _process_rss_bytes(pid)
    return total, parent_rss


def _normalize_session_op(raw_op: Any) -> str | None:
    if not isinstance(raw_op, str):
        return None
    cleaned = " ".join(raw_op.strip().lower().split())
    if cleaned in _SESSION_READONLY_ALIASES:
        return _SESSION_READONLY_ALIASES[cleaned]
    return cleaned.replace("_", "-")


def _is_stdin_session_argv(argv: list[str]) -> bool:
    """True ONLY when `session` reads its spec strictly from stdin via `--spec -` / `--spec=-`.

    Note: positional `session -` in `team.py` reads a literal disk file named `-`, NOT stdin,
    so it MUST fail closed here (#04).
    """
    if not argv or argv[0] != "session":
        return False
    saw_stdin_source = False
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--spec":
            if i + 1 >= len(argv) or argv[i + 1] != "-":
                return False
            saw_stdin_source = True
            i += 2
            continue
        if tok.startswith("--spec="):
            if tok[len("--spec="):] != "-":
                return False
            saw_stdin_source = True
            i += 1
            continue
        if tok in ("--format", "--output", "--lang"):
            if i + 1 >= len(argv):
                return False
            i += 2
            continue
        if tok.startswith(("--format=", "--output=", "--lang=")) or tok == "--fail-on-verdict":
            i += 1
            continue
        # Any positional arg (including `session -` or `session spec.json`) or unknown flag -> fail-closed.
        return False
    return saw_stdin_source


def _is_team_pool_eligible(argv: list[str], stdin: str | None) -> bool:
    """Deny-by-default gate: only deterministic, read-only `team` calls without file-write or
    network side effects enter the resident pool; everything else stays on one-shot."""
    if not argv:
        return False
    # Strip optional leading `--lang <val>` / `--lang=<val>` prefix before checking command.
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok == "--lang" and idx + 1 < len(argv):
            idx += 2
            continue
        if tok.startswith("--lang="):
            idx += 1
            continue
        break
    eff = argv[idx:]
    if not eff:
        return False

    for tok in eff:
        if tok in _TEAM_POOL_DISALLOWED_FLAGS or tok.startswith("--out="):
            return False

    cmd = eff[0]
    if cmd == "session":
        # Fail-closed unless spec arrives strictly via stdin and every step is whitelisted read-only.
        if not stdin or not _is_stdin_session_argv(eff):
            return False
        try:
            ops = json.loads(stdin)
        except ValueError:
            return False
        if not isinstance(ops, list) or not ops:
            return False
        for step in ops:
            if not isinstance(step, dict) or "out" in step:
                return False
            norm_op = _normalize_session_op(step.get("op"))
            if norm_op == "landscape":
                if step.get("no_cache") is not True:
                    return False
                continue
            if norm_op not in _TEAM_POOL_READONLY_OPS:
                return False
        return True

    # Two-token operation groups (`ground`, `inspect`, `sim`, `library`, `tune speed-ladder`)
    if cmd in ("ground", "inspect", "sim", "library"):
        if len(eff) < 2:
            return False
        canon = _TEAM_POOL_GROUP_READONLY.get((cmd, eff[1]))
        if canon is None:
            return False
        if canon == "landscape" and "--no-cache" not in eff[2:]:
            return False
        return True

    if cmd == "tune" and len(eff) >= 2 and eff[1] == "speed-ladder":
        return True

    if cmd == "landscape":
        return "--no-cache" in eff[1:]

    return cmd in _TEAM_POOL_READONLY_OPS


class WorkerError(RuntimeError):
    """A request could not be served (timeout, hard CLI failure, or one-shot fallback failed).
    Raised instead of letting a bare exception escape as an unshaped HTTP 500."""


class WorkerTimeoutError(WorkerError):
    """Distinct timeout subclass so routes map timeouts to 504 and other hard failures to 502."""


class _Worker:
    def __init__(self, cli_id: str):
        self.cli_id = cli_id
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.last_used = 0.0        # monotonic ts of the last request (for idle reclamation)
        self._closing = False

    def reap_if_idle(self, max_idle: float, now: float) -> None:
        """Kill this worker's process if it has sat idle past `max_idle` seconds (online idle
        reclamation, §8). Non-blocking on the lock: if a request holds it the worker is busy,
        i.e. not idle, so we skip. The next request lazily respawns."""
        if not self.lock.acquire(blocking=False):
            return
        try:
            if (self.proc is not None and self.proc.poll() is None
                    and now - self.last_used > max_idle):
                self._kill()
        finally:
            self.lock.release()

    def _spawn(self) -> None:
        self.proc = _spawn_serve_proc(self.cli_id)

    def _kill(self) -> None:
        proc = self.proc
        self.proc = None
        _kill_process_tree(proc)

    def signal_shutdown(self) -> None:
        self._closing = True
        _terminate_process_tree_only(self.proc)

    def request(self, argv: list[str], stdin: str | None, timeout: float) -> dict:
        deadline = time.monotonic() + float(timeout)
        wait_rem = deadline - time.monotonic()
        if wait_rem <= 0.0 or not self.lock.acquire(timeout=wait_rem):
            raise WorkerTimeoutError(f"{self.cli_id} {argv[:2]} timed out after {timeout:.0f}s")
        try:
            generation_retried = False
            while True:
                if self._closing:
                    raise WorkerError(f"{self.cli_id} {argv[:2]} aborted: worker pool shutting down")
                self.last_used = time.monotonic()
                timed_out = False
                timer: threading.Timer | None = None
                try:
                    rem = deadline - time.monotonic()
                    if rem <= 0.05:
                        raise WorkerTimeoutError(f"{self.cli_id} {argv[:2]} timed out after {timeout:.0f}s")
                    if self.proc is None or self.proc.poll() is not None:
                        self._kill()
                        self._spawn()
                    proc = self.proc
                    assert proc is not None and proc.stdin is not None and proc.stdout is not None
                    line = json.dumps({"argv": argv, "stdin": stdin, "check_generation": True}, ensure_ascii=False)

                    def _fire() -> None:
                        nonlocal timed_out
                        timed_out = True
                        # Terminate OS process tree ONLY; never close parent Python streams from
                        # this timer thread while the request thread is inside write/readline.
                        _terminate_process_tree_only(proc)

                    timer = threading.Timer(max(0.05, deadline - time.monotonic()), _fire)
                    timer.start()
                    try:
                        proc.stdin.write(line + "\n")
                        proc.stdin.flush()
                        out = proc.stdout.readline()
                    finally:
                        timer.cancel()

                    if timed_out:
                        self._kill()
                        raise WorkerTimeoutError(
                            f"{self.cli_id} {argv[:2]} timed out after {timeout:.0f}s")
                    resp = json.loads(out)
                    if resp.get("worker_error") == "data_generation_changed":
                        self._kill()
                        if not generation_retried and (deadline - time.monotonic()) > 0.5:
                            generation_retried = True
                            continue
                        raise RuntimeError("data_generation_changed")
                    if resp.get("worker_error"):
                        raise RuntimeError(resp["worker_error"])
                    return {"ok": bool(resp.get("ok")), "stdout": str(resp.get("stdout", "")),
                            "exit": int(resp.get("exit", 0))}
                except WorkerError:
                    raise
                except Exception:
                    if timed_out:
                        self._kill()
                        raise WorkerTimeoutError(
                            f"{self.cli_id} {argv[:2]} timed out after {timeout:.0f}s") from None
                    # Fast protocol fault (worker crashed / emitted garbage): degrade THIS request
                    # to a one-shot subprocess using ONLY the remaining timeout budget.
                    self._kill()
                    if self._closing:
                        raise WorkerError(f"{self.cli_id} {argv[:2]} aborted: worker pool shutting down") from None
                    rem = deadline - time.monotonic()
                    if rem <= 0.1:
                        raise WorkerTimeoutError(
                            f"{self.cli_id} {argv[:2]} timed out after {timeout:.0f}s") from None
                    try:
                        return runner.run_cli(self.cli_id, argv, stdin, timeout=rem)
                    except subprocess.TimeoutExpired as e:
                        raise WorkerTimeoutError(
                            f"{self.cli_id} {argv[:2]} timed out after {timeout:.0f}s") from e
                    except runner.SkillError as e:
                        raise WorkerError(f"{self.cli_id} {argv[:2]} failed: {e}") from e
        finally:
            self.lock.release()


class _TeamSlot:
    """One bounded slot in the opt-in resident `team` worker pool."""

    def __init__(self, slot_id: int) -> None:
        self.slot_id = slot_id
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.requests_served = 0
        self.last_used = 0.0

    def close_gracefully(self, grace: float = 1.5) -> None:
        proc = self.proc
        self.proc = None
        self.requests_served = 0
        _close_gracefully(proc, grace=grace)

    def kill_tree(self) -> None:
        proc = self.proc
        self.proc = None
        self.requests_served = 0
        _kill_process_tree(proc)


class _TeamWorkerPool:
    """Bounded opt-in pool of resident `team.py` `_serve.py` workers (frontend/design.md §4.1).

    Invariants:
    - Strictly bounded concurrency (`slots` <= `ONESHOT_LIMIT`, sharing the parent's `ONESHOT_LIMIT`
      semaphore so resident + one-shot total never exceeds `ONESHOT_LIMIT`).
    - Single shared deadline across queue wait, spawn, stdin write, execution, generation recycle,
      and fallback.
    - Race-free timeout reclamation: timer only terminates OS process tree (never closes live parent
      pipe objects); request thread handles pipe closure and raises `WorkerTimeoutError` without
      ever retrying on timeout.
    - Non-blocking `shutdown()` signals all active worker trees immediately before reclaiming locks.
    - Error semantics match `runner.run_cli`: non-zero exit with empty stdout raises `WorkerError`.
    """

    def __init__(self, slots: int, max_requests: int) -> None:
        self.max_slots = max(1, int(slots))
        self.max_requests = max(1, int(max_requests))
        self._slots = [_TeamSlot(i) for i in range(self.max_slots)]
        self._idle: queue.LifoQueue[_TeamSlot] = queue.LifoQueue(maxsize=self.max_slots)
        for slot in reversed(self._slots):
            self._idle.put(slot)
        self._closing = False
        self._stats_lock = threading.Lock()
        self._requests = 0
        self._recycles = 0
        self._generation_recycles = 0
        self._fallbacks = 0
        self._timeouts = 0

    def request(self, argv: list[str], stdin: str | None, timeout: float, deadline: float) -> dict:
        if self._closing:
            raise WorkerError(f"team {argv[:2]} rejected: worker pool shutting down")
        wait_budget = min(max(0.0, deadline - time.monotonic()), _ONESHOT_WAIT)
        try:
            slot = self._idle.get(timeout=wait_budget)
        except queue.Empty:
            if deadline - time.monotonic() <= 0.05:
                raise WorkerTimeoutError(f"team {argv[:2]} timed out after {timeout:.0f}s") from None
            raise WorkerError(
                f"team {argv[:2]} rejected: more than {self.max_slots} concurrent "
                f"resident team workers") from None
        try:
            lock_rem = deadline - time.monotonic()
            if lock_rem <= 0.0 or not slot.lock.acquire(timeout=lock_rem):
                raise WorkerTimeoutError(f"team {argv[:2]} timed out after {timeout:.0f}s")
            try:
                return self._run_in_slot(slot, argv, stdin, timeout, deadline)
            finally:
                slot.lock.release()
        finally:
            self._idle.put(slot)

    def _run_in_slot(self, slot: _TeamSlot, argv: list[str], stdin: str | None,
                     timeout: float, deadline: float) -> dict:
        with self._stats_lock:
            self._requests += 1
        generation_retried = False
        while True:
            if self._closing:
                raise WorkerError(f"team {argv[:2]} aborted: worker pool shutting down")
            slot.last_used = time.monotonic()
            rem = deadline - time.monotonic()
            if rem <= 0.05:
                with self._stats_lock:
                    self._timeouts += 1
                raise WorkerTimeoutError(f"team {argv[:2]} timed out after {timeout:.0f}s")
            timed_out = False
            try:
                if slot.proc is None or slot.proc.poll() is not None:
                    slot.kill_tree()
                    slot.proc = _spawn_serve_proc("team")
                    slot.requests_served = 0
                payload = {"argv": argv, "stdin": stdin, "check_generation": True}
                line = json.dumps(payload, ensure_ascii=False)
                proc = slot.proc
                assert proc is not None and proc.stdin is not None and proc.stdout is not None

                def _fire() -> None:
                    nonlocal timed_out
                    timed_out = True
                    # Kill OS process tree ONLY; do not close live Python streams cross-thread.
                    _terminate_process_tree_only(proc)

                timer = threading.Timer(max(0.05, deadline - time.monotonic()), _fire)
                timer.start()
                try:
                    proc.stdin.write(line + "\n")
                    proc.stdin.flush()
                    out = proc.stdout.readline()
                finally:
                    timer.cancel()

                if timed_out:
                    slot.kill_tree()
                    with self._stats_lock:
                        self._timeouts += 1
                    raise WorkerTimeoutError(f"team {argv[:2]} timed out after {timeout:.0f}s")

                resp = json.loads(out)
                if resp.get("worker_error") == "data_generation_changed":
                    grace = min(1.5, max(0.05, deadline - time.monotonic()))
                    slot.close_gracefully(grace=grace)
                    with self._stats_lock:
                        self._recycles += 1
                        self._generation_recycles += 1
                    if not generation_retried and (deadline - time.monotonic()) > 0.5:
                        generation_retried = True
                        continue
                    raise RuntimeError("data_generation_changed")
                if resp.get("worker_error"):
                    raise RuntimeError(resp["worker_error"])

                slot.requests_served += 1
                slot.last_used = time.monotonic()
                if resp.get("worker_degraded") or slot.requests_served >= self.max_requests:
                    grace = min(1.5, max(0.05, deadline - time.monotonic()))
                    slot.close_gracefully(grace=grace)
                    with self._stats_lock:
                        self._recycles += 1

                exit_code = int(resp.get("exit", 0))
                stdout_text = str(resp.get("stdout", ""))
                stderr_text = str(resp.get("stderr", ""))
                # Match `runner.run_cli` error contract identically (design §4.1): non-zero exit
                # with empty stdout is a hard CLI failure (`WorkerError`), not a silent empty string.
                if exit_code != 0 and not stdout_text.strip():
                    raise WorkerError(
                        f"team {argv[:2]} failed (exit {exit_code}): {stderr_text.strip()[:500]}"
                    )
                return {"ok": exit_code == 0, "stdout": stdout_text, "exit": exit_code}
            except WorkerError:
                raise
            except Exception:
                if timed_out:
                    slot.kill_tree()
                    with self._stats_lock:
                        self._timeouts += 1
                    raise WorkerTimeoutError(
                        f"team {argv[:2]} timed out after {timeout:.0f}s") from None
                slot.kill_tree()
                if self._closing:
                    raise WorkerError(f"team {argv[:2]} aborted: worker pool shutting down") from None
                with self._stats_lock:
                    self._fallbacks += 1
                rem = deadline - time.monotonic()
                if rem <= 0.1:
                    with self._stats_lock:
                        self._timeouts += 1
                    raise WorkerTimeoutError(
                        f"team {argv[:2]} timed out after {timeout:.0f}s") from None
                try:
                    return runner.run_cli("team", argv, stdin, timeout=rem)
                except subprocess.TimeoutExpired as e:
                    with self._stats_lock:
                        self._timeouts += 1
                    raise WorkerTimeoutError(
                        f"team {argv[:2]} timed out after {timeout:.0f}s") from e
                except runner.SkillError as e:
                    raise WorkerError(f"team {argv[:2]} failed: {e}") from e

    def reap_idle(self, max_idle: float, now: float) -> None:
        for slot in self._slots:
            if not slot.lock.acquire(blocking=False):
                continue
            try:
                if (slot.proc is not None and slot.proc.poll() is None
                        and now - slot.last_used > max_idle):
                    slot.close_gracefully()
                    with self._stats_lock:
                        self._recycles += 1
            finally:
                slot.lock.release()

    def shutdown(self) -> None:
        self._closing = True
        # First interrupt any in-flight blocking worker immediately so `shutdown()` never stalls
        # waiting up to `TEAM_TIMEOUT` (600s) for a busy slot lock.
        for slot in self._slots:
            if not slot.lock.acquire(blocking=False):
                _terminate_process_tree_only(slot.proc)
            else:
                try:
                    slot.close_gracefully()
                finally:
                    slot.lock.release()
        # Reclaim remaining slots once their interrupted workers exit.
        for slot in self._slots:
            if slot.lock.acquire(timeout=3.0):
                try:
                    slot.kill_tree()
                finally:
                    slot.lock.release()

    def stats(self) -> dict[str, Any]:
        active_pids: list[int] = []
        tree_rss = 0
        parent_rss = 0
        for slot in self._slots:
            proc = slot.proc
            if proc is not None and proc.poll() is None:
                pid = int(proc.pid)
                active_pids.append(pid)
                t_rss, p_rss = _process_tree_rss_bytes(pid)
                tree_rss += t_rss
                parent_rss += p_rss
        with self._stats_lock:
            return {
                "enabled": True,
                "mode": "resident_pool",
                "slots": self.max_slots,
                "maxRequests": self.max_requests,
                "requests": self._requests,
                "recycles": self._recycles,
                "generationRecycles": self._generation_recycles,
                "fallbacks": self._fallbacks,
                "timeouts": self._timeouts,
                "activePids": active_pids,
                "rssBytes": tree_rss,
                "parentRssBytes": parent_rss,
            }


# Memory ceiling for the deterministic lane, not a backstop above the semaphores.
#
# A one-shot `team.py session` is a whole process tree (fresh interpreter + skill import + its
# lazily spawned dex/meta/ncp siblings). design §9.1: concurrent trees share NOTHING, so total
# RSS is strictly linear in this number, and it is the same limit the lane semaphores and the
# deterministic executor width are all spending — raising any one of them without raising the
# others just moves the queue somewhere less visible.
#
# Size it from the host with `frontend/bridge/tools/capacity_benchmark.py`. On the 2-vCPU host the
# deterministic optimum is 2 in flight (throughput peaks there and falls past it), and the lane
# semaphores already hold that line; 4 leaves room for the builder's own tree plus a transient
# overlap without letting an unbounded fan-out reach the cgroup. Per-request RSS varies with the
# operator mix — a validate that only touches dex is far cheaper than a tune that loads the calc
# engine — so re-measure rather than scaling this by core count alone.
ONESHOT_LIMIT = int(os.environ.get("PCUI_ONESHOT_LIMIT") or 4)
_ONESHOT_WAIT = 30.0
TEAM_POOL_DEFAULT_SLOTS = max(1, min(2, ONESHOT_LIMIT))
TEAM_POOL_DEFAULT_MAX_REQUESTS = 64


class WorkerPool:
    def __init__(
        self,
        *,
        team_worker_pool: bool | None = None,
        team_worker_slots: int | None = None,
        team_worker_max_requests: int | None = None,
    ) -> None:
        self._workers = {cli_id: _Worker(cli_id) for cli_id in WORKER_CLIS}
        self._oneshot = threading.BoundedSemaphore(ONESHOT_LIMIT)
        pool_enabled = (
            _env_flag("PCUI_TEAM_WORKER_POOL", False)
            if team_worker_pool is None else bool(team_worker_pool)
        )
        raw_slots = (
            int(os.environ.get("PCUI_TEAM_WORKER_SLOTS") or TEAM_POOL_DEFAULT_SLOTS)
            if team_worker_slots is None else int(team_worker_slots)
        )
        clamped_slots = max(1, min(raw_slots, max(1, ONESHOT_LIMIT)))
        raw_max_req = (
            int(os.environ.get("PCUI_TEAM_WORKER_MAX_REQUESTS") or TEAM_POOL_DEFAULT_MAX_REQUESTS)
            if team_worker_max_requests is None else int(team_worker_max_requests)
        )
        self._team_pool: _TeamWorkerPool | None = (
            _TeamWorkerPool(clamped_slots, max(1, raw_max_req)) if pool_enabled else None
        )
        self._oneshot_fallthrough = 0
        self._fallthrough_lock = threading.Lock()

    def request(self, cli_id: str, argv: list[str], stdin: str | None = None,
                timeout: float = 60.0) -> dict:
        """{ok, stdout, exit} for one CLI invocation. `team` defaults to one-shot subprocesses
        and uses the bounded resident pool only when opted in (`PCUI_TEAM_WORKER_POOL=1`) and
        the invocation passes the strict read-only allowlist (§4.1)."""
        deadline = time.monotonic() + float(timeout)
        w = self._workers.get(cli_id)
        if w is not None:
            return w.request(argv, stdin, timeout)

        use_team_pool = False
        if cli_id == "team" and self._team_pool is not None:
            if _is_team_pool_eligible(argv, stdin):
                use_team_pool = True
            else:
                with self._fallthrough_lock:
                    self._oneshot_fallthrough += 1

        # Both resident team workers and one-shot processes share the single `ONESHOT_LIMIT`
        # concurrency ceiling so total active `team` trees never exceed `ONESHOT_LIMIT`.
        wait_budget = min(max(0.0, deadline - time.monotonic()), _ONESHOT_WAIT)
        if not self._oneshot.acquire(timeout=wait_budget):
            if deadline - time.monotonic() <= 0.05:
                raise WorkerTimeoutError(f"{cli_id} {argv[:2]} timed out after {timeout:.0f}s")
            raise WorkerError(
                f"{cli_id} {argv[:2]} rejected: more than {ONESHOT_LIMIT} concurrent "
                f"skill processes")
        try:
            if use_team_pool and self._team_pool is not None:
                return self._team_pool.request(argv, stdin, timeout, deadline)
            rem = deadline - time.monotonic()
            if rem <= 0.05:
                raise WorkerTimeoutError(f"{cli_id} {argv[:2]} timed out after {timeout:.0f}s")
            try:
                return runner.run_cli(cli_id, argv, stdin, timeout=rem)
            except subprocess.TimeoutExpired as e:
                raise WorkerTimeoutError(f"{cli_id} {argv[:2]} timed out after {timeout:.0f}s") from e
            except runner.SkillError as e:
                raise WorkerError(f"{cli_id} {argv[:2]} failed: {e}") from e
        finally:
            self._oneshot.release()

    def request_json(self, cli_id: str, argv: list[str], stdin: str | None = None,
                     timeout: float = 60.0):
        return json.loads(self.request(cli_id, argv, stdin, timeout)["stdout"])

    def team_pool_stats(self) -> dict[str, Any]:
        """Telemetry snapshot for paired benchmarks & rollback verification."""
        with self._fallthrough_lock:
            fallthrough = self._oneshot_fallthrough
        if self._team_pool is None:
            return {
                "enabled": False,
                "mode": "oneshot",
                "slots": 0,
                "maxRequests": 0,
                "requests": 0,
                "recycles": 0,
                "generationRecycles": 0,
                "fallbacks": 0,
                "timeouts": 0,
                "oneshotFallthrough": fallthrough,
                "activePids": [],
                "rssBytes": 0,
                "parentRssBytes": 0,
            }
        out = self._team_pool.stats()
        out["oneshotFallthrough"] = fallthrough
        return out

    def reap_idle(self, max_idle_seconds: float) -> None:
        """Reclaim every resident worker idle past the threshold (online-only, §8). Cheap and
        lock-safe; a busy worker is skipped and a reclaimed one respawns on its next request."""
        now = time.monotonic()
        for w in self._workers.values():
            w.reap_if_idle(max_idle_seconds, now)
        if self._team_pool is not None:
            self._team_pool.reap_idle(max_idle_seconds, now)

    def shutdown(self) -> None:
        for w in self._workers.values():
            w.signal_shutdown()
        for w in self._workers.values():
            if w.lock.acquire(timeout=3.0):
                try:
                    w._kill()
                finally:
                    w.lock.release()
        if self._team_pool is not None:
            self._team_pool.shutdown()
