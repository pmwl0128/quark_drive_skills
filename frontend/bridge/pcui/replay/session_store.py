"""Bounded in-memory LRU + TTL store for active ReplaySession objects with owner isolation and busy leases."""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from .session import ReplaySession


class SessionStoreError(ValueError):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass
class _Entry:
    owner_id: str
    session: ReplaySession
    expires_at: float
    busy: bool = False


class ReplaySessionStore:
    """Thread-safe bounded LRU session pool mirroring `diagnosis_context.py` discipline."""

    def __init__(
        self,
        *,
        max_sessions: int = 64,
        idle_ttl_seconds: float = 1800.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.max_sessions = max_sessions
        self.idle_ttl_seconds = idle_ttl_seconds
        self.clock = clock
        self._lock = threading.RLock()
        self._entries: OrderedDict[str, _Entry] = OrderedDict()

    def _prune(self) -> None:
        now = self.clock()
        for sid, ent in list(self._entries.items()):
            if ent.expires_at <= now and not ent.busy:
                del self._entries[sid]

    @staticmethod
    def _iso(ts: float) -> str:
        return datetime.fromtimestamp(ts, timezone.utc).isoformat()

    def active_count_for_owner(self, owner_id: str) -> int:
        with self._lock:
            self._prune()
            return sum(1 for ent in self._entries.values() if ent.owner_id == owner_id)

    def put(self, owner_id: str, session: ReplaySession, *, owner_cap: int = 3) -> str:
        with self._lock:
            self._prune()
            if owner_cap > 0 and sum(1 for e in self._entries.values() if e.owner_id == owner_id) >= owner_cap:
                raise SessionStoreError(
                    "concurrent_sessions_limit",
                    f"API key reached max concurrent replay sessions ({owner_cap}); end or delete an active session first",
                    status=429,
                )
            while len(self._entries) >= self.max_sessions:
                victim = next((sid for sid, e in self._entries.items() if not e.busy), None)
                if victim is None:
                    raise SessionStoreError("server_busy", "all replay session slots are currently busy", status=503)
                del self._entries[victim]
            exp = self.clock() + self.idle_ttl_seconds
            self._entries[session.session_id] = _Entry(owner_id=owner_id, session=session, expires_at=exp)
            self._entries.move_to_end(session.session_id)
            return self._iso(exp)

    def acquire(self, owner_id: str, session_id: str) -> tuple[ReplaySession, str]:
        with self._lock:
            self._prune()
            ent = self._entries.get(session_id)
            if ent is None or ent.owner_id != owner_id:
                raise SessionStoreError("session_not_found", "replay session not found or expired", status=404)
            if ent.busy:
                raise SessionStoreError("session_busy", "replay session is currently processing another request", status=409)
            ent.busy = True
            ent.expires_at = self.clock() + self.idle_ttl_seconds
            self._entries.move_to_end(session_id)
            return ent.session, self._iso(ent.expires_at)

    def release(self, session_id: str, *, remove: bool = False) -> None:
        with self._lock:
            ent = self._entries.get(session_id)
            if ent is None:
                return
            ent.busy = False
            if remove:
                self._entries.pop(session_id, None)
            else:
                ent.expires_at = self.clock() + self.idle_ttl_seconds

    def delete(self, owner_id: str, session_id: str) -> bool:
        with self._lock:
            self._prune()
            ent = self._entries.get(session_id)
            if ent is None or ent.owner_id != owner_id:
                return False
            if ent.busy:
                raise SessionStoreError("session_busy", "cannot delete a busy replay session", status=409)
            del self._entries[session_id]
            return True

    def stats(self) -> dict[str, int]:
        with self._lock:
            self._prune()
            return {
                "active": len(self._entries),
                "busy": sum(1 for e in self._entries.values() if e.busy),
                "capacity": self.max_sessions,
            }

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
