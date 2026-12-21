"""Read-only runtime adapters for ``quark_core``.

All modules under ``quark_core.adapters`` are strictly read-only:
  - zero filesystem writes, zero network calls, zero subprocesses;
  - zero reverse imports of CLI scripts, Bridge (``pcui``), ``dev``, ``model_train``, or private ``replay``;
  - safe for offline, read-only media, no-config, and isolated packaged execution.
"""
from __future__ import annotations

__all__ = ("calc_host", "dex", "env", "host")
