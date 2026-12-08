"""External tool API key registry for the public Replay Inference API.

Unlike `tester_keys.py` (browser device-cookie bound), external tool API keys authenticate
headless scripts, desktop replay tools, and third-party web clients without cookies:
  - Token format: `qdk_<16hex-id>_<32+urlsafe>` (only SHA-256 hash stored; plaintext shown once)
  - Per-key controls: concurrent session cap, per-minute rate limit, UTC daily turn budget,
    optional LLM review grant + daily/total token budgets, matched-team visibility, and CORS origins
  - Separate SQLite store (`PCUI_DATA_DIR/api-keys.db`) with append-only `api_key_events` audit trail
  - CLI management: `python -m pcui.online.api_keys create|list|rotate|revoke|set-limits|events`
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..paths import data_dir

API_KEY_RE = re.compile(r"qdk_([0-9a-f]{16})_([A-Za-z0-9_-]{32,})\Z")


class ApiKeyError(Exception):
    def __init__(self, code: str, message: str, status: int = 401, key_id: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.key_id = key_id


@dataclass(frozen=True)
class ApiKeyGrant:
    key_id: str
    label: str
    holder: str
    max_concurrent_sessions: int
    rate_per_minute: int
    daily_turn_budget: int | None
    allow_llm_review: bool
    daily_llm_token_budget: int | None
    total_llm_token_budget: int | None
    allow_matched_teams: bool
    allowed_origins: tuple[str, ...]


@dataclass(frozen=True)
class ApiKeyLlmReservation:
    key_id: str
    day: str
    amount: int
    route: str


def _now() -> int:
    return int(time.time())


def _day(offset_days: int = 0) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() - offset_days * 86400))


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _parse_origins(raw: str) -> tuple[str, ...]:
    parts = [p.strip().rstrip("/") for p in (raw or "*").split(",") if p.strip()]
    return tuple(parts) if parts else ("*",)


class ApiKeyStore:
    """Persistent external API key store with per-key rate, turn-quota, and LLM-budget enforcement."""

    def __init__(self, db_path: Path) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._rate_windows: dict[str, deque[float]] = {}
        self._con = sqlite3.connect(self.path, check_same_thread=False, timeout=10)
        self._con.row_factory = sqlite3.Row
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.execute("PRAGMA synchronous=NORMAL")
        self._con.execute("PRAGMA busy_timeout=10000")
        with self._con:
            self._con.execute(
                """
                CREATE TABLE IF NOT EXISTS api_keys (
                    id TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    holder TEXT NOT NULL DEFAULT '',
                    token_hash BLOB NOT NULL,
                    generation INTEGER NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0,
                    max_concurrent_sessions INTEGER NOT NULL DEFAULT 3,
                    rate_per_minute INTEGER NOT NULL DEFAULT 60,
                    daily_turn_budget INTEGER DEFAULT 500,
                    allow_llm_review INTEGER NOT NULL DEFAULT 0,
                    daily_llm_token_budget INTEGER,
                    total_llm_token_budget INTEGER,
                    total_llm_spent INTEGER NOT NULL DEFAULT 0,
                    allow_matched_teams INTEGER NOT NULL DEFAULT 1,
                    allowed_origins TEXT NOT NULL DEFAULT '*',
                    created_at INTEGER NOT NULL,
                    rotated_at INTEGER NOT NULL,
                    last_used_at INTEGER
                )
                """
            )
            self._con.execute(
                """
                CREATE TABLE IF NOT EXISTS api_key_usage (
                    key_id TEXT NOT NULL,
                    day TEXT NOT NULL,
                    turns_used INTEGER NOT NULL DEFAULT 0,
                    llm_reserved INTEGER NOT NULL DEFAULT 0,
                    llm_spent INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (key_id, day)
                )
                """
            )
            self._con.execute(
                """
                CREATE TABLE IF NOT EXISTS api_key_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    key_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    detail TEXT
                )
                """
            )

    def _log_event(self, key_id: str, kind: str, detail: dict[str, Any] | None = None) -> None:
        self._con.execute(
            "INSERT INTO api_key_events (ts, key_id, kind, detail) VALUES (?, ?, ?, ?)",
            (_now(), key_id, kind, json.dumps(detail, ensure_ascii=False) if detail else None),
        )

    def _prune_usage(self) -> None:
        self._con.execute("DELETE FROM api_key_usage WHERE day < ?", (_day(3),))

    def create(
        self,
        *,
        label: str,
        holder: str = "",
        max_concurrent_sessions: int = 3,
        rate_per_minute: int = 60,
        daily_turn_budget: int | None = 500,
        allow_llm_review: bool = False,
        daily_llm_token_budget: int | None = None,
        total_llm_token_budget: int | None = None,
        allow_matched_teams: bool = True,
        allowed_origins: str = "*",
    ) -> tuple[str, str]:
        key_id = secrets.token_hex(8)
        secret = secrets.token_urlsafe(32)
        token = f"qdk_{key_id}_{secret}"
        now = _now()
        with self._lock, self._con:
            self._con.execute(
                """
                INSERT INTO api_keys (
                    id, label, holder, token_hash, generation, revoked,
                    max_concurrent_sessions, rate_per_minute, daily_turn_budget,
                    allow_llm_review, daily_llm_token_budget, total_llm_token_budget,
                    total_llm_spent, allow_matched_teams, allowed_origins,
                    created_at, rotated_at, last_used_at
                ) VALUES (?, ?, ?, ?, 1, 0, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, NULL)
                """,
                (
                    key_id, label.strip(), holder.strip()[:120], _digest(token),
                    int(max_concurrent_sessions), int(rate_per_minute),
                    int(daily_turn_budget) if daily_turn_budget is not None else None,
                    1 if allow_llm_review else 0,
                    int(daily_llm_token_budget) if daily_llm_token_budget is not None else None,
                    int(total_llm_token_budget) if total_llm_token_budget is not None else None,
                    1 if allow_matched_teams else 0,
                    allowed_origins.strip() or "*",
                    now, now,
                ),
            )
            self._log_event(key_id, "create", {"label": label, "holder": holder})
        return key_id, token

    def rotate(self, key_id: str) -> str:
        secret = secrets.token_urlsafe(32)
        token = f"qdk_{key_id}_{secret}"
        now = _now()
        with self._lock, self._con:
            cur = self._con.execute(
                "UPDATE api_keys SET token_hash=?, generation=generation+1, rotated_at=?, revoked=0 WHERE id=?",
                (_digest(token), now, key_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"unknown api key: {key_id}")
            self._log_event(key_id, "rotate", {})
        return token

    def revoke(self, key_id: str) -> None:
        with self._lock, self._con:
            cur = self._con.execute("UPDATE api_keys SET revoked=1 WHERE id=?", (key_id,))
            if cur.rowcount == 0:
                raise KeyError(f"unknown api key: {key_id}")
            self._log_event(key_id, "revoke", {})

    def set_limits(
        self,
        key_id: str,
        *,
        holder: str | None = None,
        max_concurrent_sessions: int | None = None,
        rate_per_minute: int | None = None,
        daily_turn_budget: int | None | str = "UNCHANGED",
        allow_llm_review: bool | None = None,
        daily_llm_token_budget: int | None | str = "UNCHANGED",
        total_llm_token_budget: int | None | str = "UNCHANGED",
        allow_matched_teams: bool | None = None,
        allowed_origins: str | None = None,
    ) -> None:
        sets: list[str] = []
        vals: list[Any] = []
        if holder is not None:
            sets.append("holder=?")
            vals.append(holder.strip()[:120])
        if max_concurrent_sessions is not None:
            sets.append("max_concurrent_sessions=?")
            vals.append(int(max_concurrent_sessions))
        if rate_per_minute is not None:
            sets.append("rate_per_minute=?")
            vals.append(int(rate_per_minute))
        if daily_turn_budget != "UNCHANGED":
            sets.append("daily_turn_budget=?")
            vals.append(None if daily_turn_budget is None else int(daily_turn_budget))
        if allow_llm_review is not None:
            sets.append("allow_llm_review=?")
            vals.append(1 if allow_llm_review else 0)
        if daily_llm_token_budget != "UNCHANGED":
            sets.append("daily_llm_token_budget=?")
            vals.append(None if daily_llm_token_budget is None else int(daily_llm_token_budget))
        if total_llm_token_budget != "UNCHANGED":
            sets.append("total_llm_token_budget=?")
            vals.append(None if total_llm_token_budget is None else int(total_llm_token_budget))
        if allow_matched_teams is not None:
            sets.append("allow_matched_teams=?")
            vals.append(1 if allow_matched_teams else 0)
        if allowed_origins is not None:
            sets.append("allowed_origins=?")
            vals.append(allowed_origins.strip() or "*")
        if not sets:
            return
        vals.append(key_id)
        with self._lock, self._con:
            cur = self._con.execute(f"UPDATE api_keys SET {', '.join(sets)} WHERE id=?", vals)
            if cur.rowcount == 0:
                raise KeyError(f"unknown api key: {key_id}")
            self._log_event(key_id, "set_limits", {"fields": sets})

    def authenticate(self, raw_token: str) -> ApiKeyGrant:
        m = API_KEY_RE.fullmatch((raw_token or "").strip())
        if not m:
            raise ApiKeyError("invalid_api_key", "missing or malformed API key", status=401)
        key_id = m.group(1)
        digest = _digest(raw_token.strip())
        now = _now()
        with self._lock, self._con:
            row = self._con.execute("SELECT * FROM api_keys WHERE id=?", (key_id,)).fetchone()
            if row is None or not hmac.compare_digest(bytes(row["token_hash"]), digest):
                if row is not None:
                    self._log_event(key_id, "refused", {"reason": "bad_secret"})
                raise ApiKeyError("invalid_api_key", "invalid API key", status=401, key_id=key_id)
            if row["revoked"]:
                self._log_event(key_id, "refused", {"reason": "revoked"})
                raise ApiKeyError("api_key_revoked", "API key has been revoked", status=403, key_id=key_id)
            self._con.execute("UPDATE api_keys SET last_used_at=? WHERE id=?", (now, key_id))
            return ApiKeyGrant(
                key_id=str(row["id"]),
                label=str(row["label"]),
                holder=str(row["holder"]),
                max_concurrent_sessions=int(row["max_concurrent_sessions"]),
                rate_per_minute=int(row["rate_per_minute"]),
                daily_turn_budget=int(row["daily_turn_budget"]) if row["daily_turn_budget"] is not None else None,
                allow_llm_review=bool(row["allow_llm_review"]),
                daily_llm_token_budget=int(row["daily_llm_token_budget"]) if row["daily_llm_token_budget"] is not None else None,
                total_llm_token_budget=int(row["total_llm_token_budget"]) if row["total_llm_token_budget"] is not None else None,
                allow_matched_teams=bool(row["allow_matched_teams"]),
                allowed_origins=_parse_origins(str(row["allowed_origins"])),
            )

    def check_rate_limit(self, grant: ApiKeyGrant) -> None:
        if grant.rate_per_minute <= 0:
            return
        now = time.monotonic()
        with self._lock:
            dq = self._rate_windows.setdefault(grant.key_id, deque())
            cutoff = now - 60.0
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= grant.rate_per_minute:
                raise ApiKeyError(
                    "rate_limited",
                    f"API key rate limit ({grant.rate_per_minute}/min) exceeded",
                    status=429,
                    key_id=grant.key_id,
                )
            dq.append(now)

    def consume_turn(self, grant: ApiKeyGrant, *, cost: int = 1) -> tuple[int, int | None, str]:
        day = _day()
        with self._lock, self._con:
            self._prune_usage()
            row = self._con.execute(
                "SELECT turns_used FROM api_key_usage WHERE key_id=? AND day=?",
                (grant.key_id, day),
            ).fetchone()
            used = int(row["turns_used"]) if row else 0
            if grant.daily_turn_budget is not None and used + cost > grant.daily_turn_budget:
                self._log_event(grant.key_id, "refused", {"reason": "daily_turn_budget", "used": used, "limit": grant.daily_turn_budget})
                raise ApiKeyError(
                    "daily_turn_budget_exhausted",
                    f"daily turn budget ({grant.daily_turn_budget}) exhausted",
                    status=429,
                    key_id=grant.key_id,
                )
            self._con.execute(
                """
                INSERT INTO api_key_usage (key_id, day, turns_used, llm_reserved, llm_spent)
                VALUES (?, ?, ?, 0, 0)
                ON CONFLICT (key_id, day) DO UPDATE SET turns_used = turns_used + ?
                """,
                (grant.key_id, day, cost, cost),
            )
            return used + cost, grant.daily_turn_budget, day

    def refund_turn(self, grant: ApiKeyGrant, *, cost: int, day: str) -> None:
        if cost <= 0:
            return
        with self._lock, self._con:
            self._con.execute(
                "UPDATE api_key_usage SET turns_used = MAX(0, turns_used - ?) WHERE key_id=? AND day=?",
                (int(cost), grant.key_id, day),
            )

    def reserve_llm(self, grant: ApiKeyGrant, amount: int, route: str) -> ApiKeyLlmReservation:
        if not grant.allow_llm_review:
            raise ApiKeyError("llm_review_not_allowed", "this API key is not authorized for LLM review", status=403, key_id=grant.key_id)
        day = _day()
        with self._lock, self._con:
            self._prune_usage()
            krow = self._con.execute(
                "SELECT total_llm_spent, daily_llm_token_budget, total_llm_token_budget FROM api_keys WHERE id=?",
                (grant.key_id,),
            ).fetchone()
            urow = self._con.execute(
                "SELECT llm_reserved, llm_spent FROM api_key_usage WHERE key_id=? AND day=?",
                (grant.key_id, day),
            ).fetchone()
            day_res = int(urow["llm_reserved"]) if urow else 0
            day_spent = int(urow["llm_spent"]) if urow else 0
            tot_spent = int(krow["total_llm_spent"]) if krow else 0
            if grant.daily_llm_token_budget is not None and day_res + day_spent + amount > grant.daily_llm_token_budget:
                raise ApiKeyError("llm_budget_exhausted", "API key daily LLM token budget exhausted", status=429, key_id=grant.key_id)
            if grant.total_llm_token_budget is not None and tot_spent + day_res + amount > grant.total_llm_token_budget:
                raise ApiKeyError("llm_budget_exhausted", "API key total LLM token budget exhausted", status=429, key_id=grant.key_id)
            self._con.execute(
                """
                INSERT INTO api_key_usage (key_id, day, turns_used, llm_reserved, llm_spent)
                VALUES (?, ?, 0, ?, 0)
                ON CONFLICT (key_id, day) DO UPDATE SET llm_reserved = llm_reserved + ?
                """,
                (grant.key_id, day, amount, amount),
            )
            return ApiKeyLlmReservation(key_id=grant.key_id, day=day, amount=amount, route=route)

    def settle_llm(self, reservation: ApiKeyLlmReservation, actual_tokens: int) -> None:
        spent = max(0, int(actual_tokens))
        with self._lock, self._con:
            self._con.execute(
                """
                UPDATE api_key_usage
                SET llm_reserved = MAX(0, llm_reserved - ?), llm_spent = llm_spent + ?
                WHERE key_id=? AND day=?
                """,
                (reservation.amount, spent, reservation.key_id, reservation.day),
            )
            self._con.execute(
                "UPDATE api_keys SET total_llm_spent = total_llm_spent + ? WHERE id=?",
                (spent, reservation.key_id),
            )
            self._log_event(reservation.key_id, "llm_spend", {"route": reservation.route, "tokens": spent})

    def usage_today(self, key_id: str) -> dict[str, int]:
        """Return today's UTC usage snapshot for a single key without mutating state."""
        day = _day()
        with self._lock:
            row = self._con.execute(
                "SELECT turns_used, llm_reserved, llm_spent FROM api_key_usage WHERE key_id=? AND day=?",
                (key_id, day),
            ).fetchone()
            krow = self._con.execute(
                "SELECT total_llm_spent FROM api_keys WHERE id=?",
                (key_id,),
            ).fetchone()
        return {
            "turns": int(row["turns_used"]) if row else 0,
            "llmReserved": int(row["llm_reserved"]) if row else 0,
            "llmSpent": int(row["llm_spent"]) if row else 0,
            "totalLlmSpent": int(krow["total_llm_spent"]) if krow else 0,
        }

    def list(self) -> list[dict[str, Any]]:
        day = _day()
        with self._lock:
            rows = self._con.execute(
                """
                SELECT k.*, COALESCE(u.turns_used, 0) AS today_turns,
                       COALESCE(u.llm_reserved, 0) AS today_llm_reserved,
                       COALESCE(u.llm_spent, 0) AS today_llm_spent
                FROM api_keys k
                LEFT JOIN api_key_usage u ON u.key_id = k.id AND u.day = ?
                ORDER BY k.created_at DESC
                """,
                (day,),
            ).fetchall()
        return [
            {
                "id": str(r["id"]),
                "label": str(r["label"]),
                "holder": str(r["holder"]),
                "generation": int(r["generation"]),
                "revoked": bool(r["revoked"]),
                "maxConcurrentSessions": int(r["max_concurrent_sessions"]),
                "ratePerMinute": int(r["rate_per_minute"]),
                "dailyTurnBudget": int(r["daily_turn_budget"]) if r["daily_turn_budget"] is not None else None,
                "allowLlmReview": bool(r["allow_llm_review"]),
                "dailyLlmTokenBudget": int(r["daily_llm_token_budget"]) if r["daily_llm_token_budget"] is not None else None,
                "totalLlmTokenBudget": int(r["total_llm_token_budget"]) if r["total_llm_token_budget"] is not None else None,
                "allowMatchedTeams": bool(r["allow_matched_teams"]),
                "allowedOrigins": list(_parse_origins(str(r["allowed_origins"]))),
                "today": {
                    "turns": int(r["today_turns"]),
                    "llmReserved": int(r["today_llm_reserved"]),
                    "llmSpent": int(r["today_llm_spent"]),
                },
                "totalLlmSpent": int(r["total_llm_spent"]),
                "createdAt": int(r["created_at"]),
                "rotatedAt": int(r["rotated_at"]),
                "lastUsedAt": int(r["last_used_at"]) if r["last_used_at"] is not None else None,
            }
            for r in rows
        ]

    def events(self, *, key_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            if key_id:
                rows = self._con.execute(
                    "SELECT * FROM api_key_events WHERE key_id=? ORDER BY seq DESC LIMIT ?",
                    (key_id, int(limit)),
                ).fetchall()
            else:
                rows = self._con.execute(
                    "SELECT * FROM api_key_events ORDER BY seq DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
        return [
            {
                "seq": int(r["seq"]),
                "ts": int(r["ts"]),
                "keyId": str(r["key_id"]),
                "kind": str(r["kind"]),
                "detail": json.loads(r["detail"]) if r["detail"] else None,
            }
            for r in rows
        ]

    def close(self) -> None:
        with self._lock:
            self._con.close()


def _parse_budget(val: str | None) -> int | None:
    if val is None or val.lower() == "unlimited":
        return None
    return int(val)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Manage Quark Drive external Replay API keys")
    ap.add_argument("--db", default=str(data_dir() / "api-keys.db"))
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("create")
    c.add_argument("--label", required=True)
    c.add_argument("--holder", default="")
    c.add_argument("--max-sessions", type=int, default=3)
    c.add_argument("--rate-per-min", type=int, default=60)
    c.add_argument("--daily-turns", default="500")
    c.add_argument("--allow-llm", action="store_true")
    c.add_argument("--daily-llm-tokens", default="unlimited")
    c.add_argument("--total-llm-tokens", default="unlimited")
    c.add_argument("--no-matched-teams", action="store_true")
    c.add_argument("--origins", default="*")

    sub.add_parser("list")
    rot = sub.add_parser("rotate")
    rot.add_argument("key_id")
    rev = sub.add_parser("revoke")
    rev.add_argument("key_id")

    sl = sub.add_parser("set-limits")
    sl.add_argument("key_id")
    sl.add_argument("--holder")
    sl.add_argument("--max-sessions", type=int)
    sl.add_argument("--rate-per-min", type=int)
    sl.add_argument("--daily-turns")
    sl.add_argument("--allow-llm", choices=["true", "false"])
    sl.add_argument("--daily-llm-tokens")
    sl.add_argument("--total-llm-tokens")
    sl.add_argument("--allow-matched-teams", choices=["true", "false"])
    sl.add_argument("--origins")

    ev = sub.add_parser("events")
    ev.add_argument("--key")
    ev.add_argument("--limit", type=int, default=50)

    ns = ap.parse_args(argv)
    store = ApiKeyStore(Path(ns.db))
    try:
        if ns.cmd == "create":
            kid, tok = store.create(
                label=ns.label,
                holder=ns.holder,
                max_concurrent_sessions=ns.max_sessions,
                rate_per_minute=ns.rate_per_min,
                daily_turn_budget=_parse_budget(ns.daily_turns),
                allow_llm_review=ns.allow_llm,
                daily_llm_token_budget=_parse_budget(ns.daily_llm_tokens),
                total_llm_token_budget=_parse_budget(ns.total_llm_tokens),
                allow_matched_teams=not ns.no_matched_teams,
                allowed_origins=ns.origins,
            )
            print(json.dumps({"id": kid, "token": tok}, ensure_ascii=False))
        elif ns.cmd == "list":
            print(json.dumps(store.list(), ensure_ascii=False, indent=2))
        elif ns.cmd == "rotate":
            tok = store.rotate(ns.key_id)
            print(json.dumps({"id": ns.key_id, "token": tok}, ensure_ascii=False))
        elif ns.cmd == "revoke":
            store.revoke(ns.key_id)
            print(json.dumps({"ok": True, "id": ns.key_id}))
        elif ns.cmd == "set-limits":
            store.set_limits(
                ns.key_id,
                holder=ns.holder,
                max_concurrent_sessions=ns.max_sessions,
                rate_per_minute=ns.rate_per_min,
                daily_turn_budget=_parse_budget(ns.daily_turns) if ns.daily_turns is not None else "UNCHANGED",
                allow_llm_review=(ns.allow_llm == "true") if ns.allow_llm is not None else None,
                daily_llm_token_budget=_parse_budget(ns.daily_llm_tokens) if ns.daily_llm_tokens is not None else "UNCHANGED",
                total_llm_token_budget=_parse_budget(ns.total_llm_tokens) if ns.total_llm_token_budget is not None else "UNCHANGED",
                allow_matched_teams=(ns.allow_matched_teams == "true") if ns.allow_matched_teams is not None else None,
                allowed_origins=ns.origins,
            )
            print(json.dumps({"ok": True, "id": ns.key_id}))
        elif ns.cmd == "events":
            print(json.dumps(store.events(key_id=ns.key, limit=ns.limit), ensure_ascii=False, indent=2))
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
