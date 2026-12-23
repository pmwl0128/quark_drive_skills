"""Short-lived host-owned Q&A continuation contexts.

Never accepts conversation history or tool outputs from the browser: the server holds a bounded
in-memory LRU+TTL snapshot of the grounded thread (its compact provider transcript, data
snapshot identity, and delivered DTO) so follow-up turns can continuously clarify or adjust
conditions while hitting upstream prefix cache and spending ordinary daily Q&A quota per turn.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import secrets
import threading
import time
from typing import Any

from ..team_assist import _digest


class QaContextError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class QaLease:
    id: str
    revision: int
    request_key: str
    state: dict[str, Any]


class QaContexts:
    """Bounded in-memory LRU+TTL store for online Q&A follow-up turns."""

    def __init__(
        self,
        *,
        turns: int | None = None,
        ttl: float = 1800.0,
        max_entries: int = 120,
        max_bytes: int = 16 * 1024 * 1024,
        clock=time.time,
    ):
        self.turns: int | None = None if turns is None else max(0, int(turns))
        self.ttl = float(ttl)
        self.max_entries = int(max_entries)
        self.max_bytes = int(max_bytes)
        self.clock = clock
        self._entries: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()

    def _prune(self) -> None:
        now = self.clock()
        for key, entry in list(self._entries.items()):
            if entry["expires"] <= now and not entry["busy"]:
                del self._entries[key]

    def _metadata(self, key: str, entry: dict[str, Any]) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "id": key,
            "revision": entry["revision"],
            "expiresAt": datetime.fromtimestamp(entry["expires"], timezone.utc).isoformat(),
        }
        if self.turns is not None:
            meta["remainingTurns"] = max(0, self.turns - entry["revision"])
        return meta

    @staticmethod
    def _state(snapshot: str, answer_doc: dict[str, Any], transcript: list[dict[str, Any]]) -> dict[str, Any]:
        clean_doc = deepcopy(answer_doc)
        clean_doc.pop("continuation", None)
        clean_doc.pop("quota", None)
        clean_doc.pop("debug", None)
        return {
            "snapshot": str(snapshot),
            "answer": clean_doc,
            "transcript": deepcopy(transcript),
        }

    @staticmethod
    def _size(state: dict[str, Any]) -> int:
        return len(json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    def create(
        self,
        owner: tuple[Any, ...],
        snapshot: str,
        answer_doc: dict[str, Any],
        transcript: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        if self.turns is not None and self.turns < 1:
            return None
        state = self._state(snapshot, answer_doc, transcript)
        size = self._size(state)
        if size > self.max_bytes:
            return None
        with self._lock:
            self._prune()
            while (
                len(self._entries) >= self.max_entries
                or sum(e["size"] for e in self._entries.values()) + size > self.max_bytes
            ):
                victim = next((k for k, e in self._entries.items() if not e["busy"]), None)
                if victim is None:
                    return None
                del self._entries[victim]
            key = secrets.token_hex(24)
            entry = {
                "owner": owner,
                "state": state,
                "revision": 0,
                "expires": self.clock() + self.ttl,
                "busy": False,
                "size": size,
                "lastRequest": None,
            }
            self._entries[key] = entry
            return self._metadata(key, entry)

    def claim(
        self,
        owner: tuple[Any, ...],
        current_snapshot: str,
        token: dict[str, Any],
        request: dict[str, Any],
    ) -> QaLease | dict[str, Any]:
        with self._lock:
            self._prune()
            key, revision = token["id"], token["revision"]
            entry = self._entries.get(key)
            if not entry or entry["owner"] != owner or entry["expires"] <= self.clock():
                raise QaContextError("context_unavailable")
            if entry["state"]["snapshot"] != current_snapshot:
                del self._entries[key]
                raise QaContextError("snapshot_changed")
            request_key = _digest(request)
            if entry["busy"]:
                raise QaContextError("context_busy")
            if revision == entry["revision"] - 1 and request_key == entry["lastRequest"]:
                replayed = deepcopy(entry["state"]["answer"])
                replayed["continuation"] = self._metadata(key, entry)
                return replayed
            if revision != entry["revision"]:
                raise QaContextError("context_conflict")
            if self.turns is not None and revision >= self.turns:
                raise QaContextError("followup_limit")
            entry["busy"] = True
            self._entries.pop(key)
            self._entries[key] = entry
            return QaLease(key, revision, request_key, deepcopy(entry["state"]))

    def complete(
        self,
        lease: QaLease,
        answer_doc: dict[str, Any],
        transcript: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        state = self._state(lease.state["snapshot"], answer_doc, transcript)
        size = self._size(state)
        with self._lock:
            entry = self._entries.get(lease.id)
            if not entry or entry["revision"] != lease.revision or not entry["busy"]:
                raise QaContextError("context_conflict")
            if entry["expires"] <= self.clock() or size > self.max_bytes:
                del self._entries[lease.id]
                return None
            while sum(e["size"] for k, e in self._entries.items() if k != lease.id) + size > self.max_bytes:
                victim = next((k for k, e in self._entries.items() if k != lease.id and not e["busy"]), None)
                if victim is None:
                    del self._entries[lease.id]
                    return None
                del self._entries[victim]
            entry.update(
                state=state,
                size=size,
                revision=lease.revision + 1,
                expires=self.clock() + self.ttl,
                busy=False,
                lastRequest=lease.request_key,
            )
            return self._metadata(lease.id, entry)

    def release(self, lease: QaLease) -> None:
        with self._lock:
            entry = self._entries.get(lease.id)
            if entry and entry["revision"] == lease.revision:
                entry["busy"] = False
            self._prune()

    def discard(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def prune(self) -> None:
        with self._lock:
            self._prune()

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
