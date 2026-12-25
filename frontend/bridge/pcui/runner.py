"""One-shot subprocess execution of a skill CLI — the correctness baseline every resident
worker falls back to (frontend/design.md §4.1: worker errors degrade here, results equivalent)."""
from __future__ import annotations

import os
import subprocess
import sys

from .paths import CLIS, python_script_cmd, skill_cwd


class SkillError(RuntimeError):
    """The CLI failed hard (no parseable stdout)."""


def run_cli(cli_id: str, argv: list[str], stdin: str | None = None,
            timeout: float = 60.0) -> dict:
    """Run one CLI invocation; returns {ok, stdout, exit}. `stdout` is the raw text the
    CLI printed — callers json.loads it (error shapes included; conventions §3 keeps
    graceful misses as parseable JSON with exit 0)."""
    cli = CLIS[cli_id]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    run_kwargs: dict = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "timeout": timeout,
        "cwd": skill_cwd(),
        "creationflags": creationflags,
        "env": {**os.environ, "PCUI_DISABLE_LOCAL_REUSE": "1"},
    }
    if stdin is None:
        run_kwargs["stdin"] = subprocess.DEVNULL
    else:
        run_kwargs["input"] = stdin
    proc = subprocess.run(python_script_cmd(cli, *argv), **run_kwargs)
    if not proc.stdout.strip() and proc.returncode != 0:
        raise SkillError(f"{cli_id} {argv[:2]} failed (exit {proc.returncode}): "
                         f"{proc.stderr.strip()[:500]}")
    return {"ok": proc.returncode == 0, "stdout": proc.stdout, "exit": proc.returncode}
