"""FastAPI app for `pcui online-serve` (frontend/design.md §2 online column, §7): the public
API face of the online site. It serves ONLY what the static projection cannot — /api/qa
(llm.qa), the builder wizard (llm.builder, §7.3), and deterministic team diagnose
(team.validate, §7.5) — plus optional static hosting for dev
parity. Trust model is the opposite of the local bridge: ordinary use is anonymous and
protected by per-identity limits plus the daily budget breaker; optional owner/tester
credentials only bypass those limits and expose no extra skill surface (§7.4). Tester keys are
device-bound; the owner dev key is reusable across the owner's devices.
Every skill call remains a whitelisted command with controlled argument construction (§7.5)."""
from __future__ import annotations

import asyncio
import functools
import hmac
import inspect
import json
import os
import re
import time
import traceback
import zlib
from collections import deque
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from starlette.middleware.gzip import GZipMiddleware
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from starlette.staticfiles import StaticFiles

from . import builder, qa
from .access_log import AccessLog
from .diagnosis_context import ContextError, DiagnosisContexts, Lease
from .jobs import JobStore
from .limits import BudgetExhausted, OnlineLimits, RateLimited
from .provider import LlmProvider, LlmUnavailable
from .qa_context import QaContextError, QaContexts, QaLease
from .tester_keys import (TOKEN_RE, AccessDenied, DeviceMismatch, TesterBudgetExhausted,
                          TesterKeyStore, TesterReservation, device_tag)
from ..team_diagnose import DIAGNOSE_TEXT_MAX, DIAGNOSE_TIMEOUT, DIAGNOSE_TOP_K, run_team_diagnose
from ..team_evidence import DiagnosisInputError, diagnosis_intent
from ..team_assist import TeamAssist, AssistToolError, _digest
from ..team_evidence import data_snapshot
from ..team_matchup import MatchupInputError, run_actual_matchup
from ..team_tune import TuneInputError, run_team_tune, run_team_tune_frontier

QA_COOKIE = "pcqa_device"
MAX_BODY = 32 * 1024            # /api/qa and /api/builder bodies are small
TEAM_ANALYSIS_MAX_BODY = 128 * 1024  # /api/team/matchup and /api/team/tune/frontier may carry multi-team fieldPoolText
OCR_MAX_BODY = 6 * 1024 * 1024  # /api/team/ocr accepts two pre-resized screenshots
QA_QUEUE_WAIT = 15.0            # seconds a request may wait for a QA slot before 429
BUILDER_QUEUE_CAP = 3           # queued builds beyond the running one before 429 busy
BUILDER_TACTICS = ("stall", "trickroom", "weather", "tailwind", "screens",
                   "pivot", "setup", "hazards")
# The public origin sits behind a CDN that drops an origin-pull connection which has produced no
# bytes for about ten seconds; nginx logs it as 499 and the visitor sees a bare network failure.
# Every endpoint that can outlast that therefore answers as an NDJSON stream which starts before
# the work does and never goes quiet for longer than this. Keep it comfortably under the cutoff.
STREAM_HEARTBEAT = 5.0
# One heartbeat line: a valid NDJSON event that carries no content.
PROGRESS_EVENT = '{"type":"progress"}\n'
MATCHUP_QUEUE_WAIT = 20.0        # deterministic lane: bounded wait, never consumes model quota
MATCHUP_WORK_UNIT_PAIRS = 30     # ceil(member_count * top_k / 30); max 6x60 costs 12 units
TUNE_QUEUE_WAIT = 20.0           # shares the heavy deterministic lane with actual matchup
_DEPLOYMENT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{2,80}\Z")
_ACCESS_PATHS = frozenset(("/api/qa", "/api/builder", "/api/team/diagnose",
                           "/api/team/matchup", "/api/team/tune", "/api/team/tune/frontier",
                           "/api/team/code", "/api/team/ocr", "/api/quota"))
# What the access log records: the metered entry points. The quota read every page load makes is
# not a use of anything, and logging it would bury the uses.
_LOGGED_PATHS = _ACCESS_PATHS - {"/api/quota"}


def _error_code(detail) -> str | None:
    """The `error.code` of an HTTPException detail built by `_err`, if it is one."""
    if isinstance(detail, dict) and isinstance(detail.get("error"), dict):
        code = detail["error"].get("code")
        return code if isinstance(code, str) else None
    return None


def _err(code: str, message: str) -> dict:
    return {"error": {"code": code, "message": message}}


async def gzip_ndjson(lines):
    """Compress an NDJSON event stream, flushing after every event.

    The response-wide GZip middleware would otherwise swallow the whole point of the heartbeat:
    zlib buffers a 20-byte event and emits nothing at all, so the socket stayed byte-silent after
    the gzip header and the CDN closed it at ten seconds exactly as before, while an identical
    `Accept-Encoding: identity` request succeeded. Z_SYNC_FLUSH costs a few bytes per event and
    keeps the payload compressed (a diagnose report is ~550 KB raw, ~60 KB gzipped).
    """
    compressor = zlib.compressobj(6, zlib.DEFLATED, 16 + zlib.MAX_WBITS)
    async for line in lines:
        chunk = compressor.compress(line.encode("utf-8")) + compressor.flush(zlib.Z_SYNC_FLUSH)
        if chunk:
            yield chunk
    tail = compressor.flush()
    if tail:
        yield tail


def create_online_app(pool, provider: LlmProvider | None, limits: OnlineLimits, *,
                      thinking_provider: LlmProvider | None = None,
                      qa_provider: LlmProvider | None = None,
                      dist_dir: Path | None = None,
                      projection_dir: Path | None = None,
                      deployment_id: str | None = None,
                      public_origin: str | None = None,
                      qa_concurrency: int = 2,
                      deterministic_workers: int = 4,
                      idle_reap_seconds: float | None = None,
                      dev_key: str | None = None,
                      smoke_key: str | None = None,
                      tester_keys: TesterKeyStore | None = None,
                      client_users=None,
                      desktop_updates=None,
                      access_log: AccessLog | None = None,
                      unmetered: bool = False,
                      jobs: JobStore | None = None,
                      enable_replay: bool | None = None,
                      battle_media_base: str | None = None) -> FastAPI:
    if projection_dir is not None and projection_dir.exists():
        projection_dir = projection_dir.resolve()
    replay_enabled = (
        os.environ.get("PCUI_ENABLE_REPLAY_API") == "1"
        if enable_replay is None else bool(enable_replay)
    )
    media_base = (
        (battle_media_base if battle_media_base is not None else os.environ.get("PCUI_BATTLE_MEDIA_BASE", ""))
        .strip() or None
    )
    replay_prefix = "/api/replay/v1"
    replay_max_body = 2 * 1024 * 1024
    replay_handles: dict | None = None
    app = FastAPI(title="pcui online", docs_url=None, redoc_url=None, openapi_url=None)
    diagnosis_contexts = DiagnosisContexts(turns=limits.cfg.diagnose_followup_limit)
    qa_contexts = QaContexts(turns=limits.cfg.qa_followup_limit)
    question_provider = qa_provider if qa_provider is not None else provider
    # Thread lanes. §7.5 says model work and CPU work must not exhaust each other, and the
    # semaphores below implement that — but every blocking call still went through
    # `asyncio.to_thread`, i.e. asyncio's implicit default executor, whose size is
    # `min(32, cpu_count + 4)`: SIX threads on a 2-vCPU host. The lane budget summed to exactly
    # that, so the separation was real at the semaphore layer and false one layer down: a burst
    # of QA requests parked on LLM round trips could starve diagnose/matchup even with a free
    # deterministic slot and an idle CPU. These pools make the split structural.
    #
    # Sizing rationale differs per lane and is deliberately NOT cpu_count-derived:
    #   llm  - pure network wait, costs a thread and no CPU, so it only needs to exceed the
    #          QA/explanation semaphores.
    #   det  - each in-flight request is an unshared team.py process tree (~210 MB RSS, about
    #          one saturated core), so its ceiling is the host, not a thread count. Measured
    #          on the 2-vCPU host, throughput peaks at concurrency 2 and DECLINES past it
    #          while latency grows — overshooting this lane is not a safe trade (design §9.1).
    #   build- one builder pipeline holds its thread for the whole 420 s deadline while
    #          interleaving LLM waits with team.py batches; it gets its own lane so that long
    #          hold can never occupy a deterministic slot.
    llm_pool = ThreadPoolExecutor(max_workers=max(4, qa_concurrency * 2),
                                  thread_name_prefix="pcui-llm")
    det_pool = ThreadPoolExecutor(max_workers=max(2, deterministic_workers),
                                  thread_name_prefix="pcui-det")
    builder_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pcui-build")
    code_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pcui-code")
    code_slots = asyncio.Semaphore(2)
    ocr_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pcui-ocr")
    ocr_slots = asyncio.Semaphore(1)
    # ClientUserStore serializes SQLite and password hashing. Keep it off the API event loop.
    client_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pcui-client")

    def _in(pool: ThreadPoolExecutor, fn, *args, **kwargs):
        """Run a blocking call on its explicit executor."""
        return asyncio.get_running_loop().run_in_executor(pool, functools.partial(fn, *args, **kwargs))
    # See the local bridge: the variant-expanded matchup grids are ~13 MB raw and ~0.8 MB gzipped.
    # This is what makes serving the full grid to a public visitor viable.
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    # QA gets its own small semaphore (§7.5: LLM and deterministic work never share one) —
    # there is no deterministic compute here at all, calc runs in the visitor's browser.
    qa_slots = asyncio.Semaphore(qa_concurrency)
    # Builder: site-wide concurrency of ONE (§7.4) — the position in line is visible via the
    # job snapshot. Separate from the QA semaphore by design (§7.5).
    builder_slots = asyncio.Semaphore(1)
    # SSE fan-out for job updates: JobStore.on_change fires from the worker thread; the
    # bridge hops onto the loop and every subscriber of that job re-reads the tiny snapshot.
    job_subs: dict[str, set[asyncio.Queue]] = {}
    loop_ref: dict[str, asyncio.AbstractEventLoop] = {}
    builder_tasks: set[asyncio.Task] = set()
    stream_tasks: set[asyncio.Task] = set()
    context_maintenance: dict[str, asyncio.Task] = {}

    def _ndjson_stream(run, request: Request) -> StreamingResponse:
        """Answer one slow request as an NDJSON event stream (see STREAM_HEARTBEAT).

        `run(emit)` performs the request off the response path and returns the final payload;
        it may call `await emit(event)` to publish an intermediate event. An HTTPException it
        raises becomes a terminal `error` event carrying the same status and detail, so a
        streaming client reports exactly what the plain JSON response would have.

        Event types: `progress` (padding, no content), `report` (an intermediate snapshot),
        `done` (`result` holds the payload) and `error`. The stream ends after `done`/`error`.
        """
        queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

        def _push(kind: str, event: dict) -> None:
            queue.put_nowait((kind, json.dumps(event, ensure_ascii=False)))

        async def emit(event: dict) -> None:
            _push(str(event.get("type") or "progress"), event)

        # A worker thread's events wait in a thread-safe deque. The loop drains it when woken, and
        # the stream drains it once more before its terminal event: the loop's wake-up can land
        # after the executor's completion, and a report pushed after `done` is never sent.
        loop = asyncio.get_running_loop()
        from_threads: deque[dict] = deque()

        def _drain() -> None:
            while from_threads:
                event = from_threads.popleft()
                _push(str(event.get("type") or "progress"), event)

        def _from_thread(event: dict) -> None:
            from_threads.append(event)
            loop.call_soon_threadsafe(_drain)
        emit.from_thread = _from_thread   # type: ignore[attr-defined]

        async def worker() -> None:
            # The HTTP status of a stream is always 200; the access log reads the real ending here.
            try:
                try:
                    result = await run(emit)
                finally:
                    _drain()
            except HTTPException as exc:
                request.state.outcome = (exc.status_code, _error_code(exc.detail))
                _push("error", {"type": "error", "status": exc.status_code,
                                "detail": exc.detail})
            except Exception:
                traceback.print_exc()   # the client gets a code, the operator gets the cause
                request.state.outcome = (500, "bad_input")
                _push("error", {"type": "error", "status": 500,
                                "detail": _err("bad_input", "request failed")})
            else:
                if not hasattr(request.state, "outcome"):
                    request.state.outcome = (200, None)
                _push("done", {"type": "done", "result": result})

        task = asyncio.create_task(worker())
        stream_tasks.add(task)
        task.add_done_callback(stream_tasks.discard)

        async def events():
            # Before the work starts, not after the first heartbeat interval: the response
            # headers themselves are flushed with this chunk, so an idle-timeout proxy in the
            # path must see the stream open immediately.
            yield PROGRESS_EVENT
            while True:
                try:
                    kind, line = await asyncio.wait_for(queue.get(),
                                                        timeout=STREAM_HEARTBEAT)
                except asyncio.TimeoutError:
                    # Valid NDJSON event which old/new clients safely ignore. An empty line may
                    # be swallowed by buffering proxies; a small object guarantees bytes.
                    yield PROGRESS_EVENT
                    continue
                yield line + "\n"
                if kind in ("done", "error"):
                    break

        headers = {"Cache-Control": "no-store", "X-Accel-Buffering": "no",
                   "Vary": "Accept-Encoding"}
        if "gzip" not in request.headers.get("accept-encoding", ""):
            return StreamingResponse(events(), media_type="application/x-ndjson",
                                     headers=headers)

        # Content-Encoding set here makes the response-wide middleware pass these bytes
        # through untouched (starlette's responder skips an already-encoded response).
        return StreamingResponse(gzip_ndjson(events()), media_type="application/x-ndjson",
                                 headers={**headers, "Content-Encoding": "gzip"})

    def _thread_reporter(emit):
        """A worker-thread callback that publishes each snapshot as a stream `report` event. The
        work runs off the loop, so the event hops back onto it; with no stream there is none."""
        if emit is None:
            return None

        def report(snapshot: dict) -> None:
            emit.from_thread({"type": "report", "report": snapshot})
        return report

    def _wants_ndjson(request: Request) -> bool:
        return "application/x-ndjson" in request.headers.get("accept", "")

    def _job_changed(job_id: str) -> None:
        loop = loop_ref.get("loop")
        if loop is None:
            return

        def _push() -> None:
            for q in job_subs.get(job_id, ()):  # snapshot re-read happens in the handler
                q.put_nowait(job_id)
        loop.call_soon_threadsafe(_push)

    if jobs is not None:
        jobs.set_on_change(_job_changed)

    def _set_cookie(response: Response, value: str) -> None:
        response.set_cookie(QA_COOKIE, value, httponly=True, samesite="lax",
                            secure=bool(public_origin and
                                        public_origin.lower().startswith("https://")),
                            max_age=180 * 24 * 3600)

    def _access_kind(request: Request) -> str:
        return getattr(request.state, "access_kind", "visitor")

    def _authorized(request: Request) -> bool:
        return _access_kind(request) in {"dev", "tester", "smoke"}

    owner_fail_windows: dict[str, deque[float]] = {}

    def _is_owner_dev_request(request: Request) -> bool:
        if not dev_key:
            return False
        if request.headers.get("x-pcui-tester-key") or request.headers.get("x-pcui-smoke-key"):
            return False
        supplied = request.headers.get("x-pcui-dev-key", "")
        return bool(supplied) and hmac.compare_digest(supplied, dev_key)

    def _require_owner_dev_key(request: Request) -> None:
        has_other = bool(request.headers.get("x-pcui-tester-key") or request.headers.get("x-pcui-smoke-key"))
        supplied = request.headers.get("x-pcui-dev-key", "")
        if has_other and supplied:
            raise HTTPException(400, _err("ambiguous_access", "multiple access keys supplied"))
        if has_other:
            raise HTTPException(403, _err("owner_auth_required", "owner management key required"))
        if not dev_key:
            raise HTTPException(503, _err("not_configured", "owner management key is not configured"))
        client_ip = request.client.host if request.client else "unknown"
        ip_bucket = limits.ip_hash(client_ip)[:16]
        now_m = time.monotonic()
        win = owner_fail_windows.setdefault(ip_bucket, deque())
        cutoff = now_m - 300.0
        while win and win[0] <= cutoff:
            win.popleft()
        if len(win) >= 15:
            raise HTTPException(429, _err("rate_limited", "too many failed authorization attempts"))
        if not supplied:
            raise HTTPException(401, _err("owner_auth_required", "owner management key required"))
        if not hmac.compare_digest(supplied, dev_key):
            win.append(now_m)
            raise HTTPException(401, _err("invalid_access_key", "invalid owner management key"))

    def _reserve_authorized(request: Request, amount: int) -> TesterReservation | None:
        if _access_kind(request) != "tester":
            return None
        if tester_keys is None:  # middleware cannot create a tester grant without the store
            raise AccessDenied("tester key store unavailable")
        return tester_keys.reserve(request.state.tester_key_id, amount, request.url.path)

    def _settle_authorized(reservation: TesterReservation | None, tokens: int) -> None:
        if reservation is not None and tester_keys is not None:
            tester_keys.settle(reservation, tokens)
        # Device-bound access bypasses the shared breaker, but its actual provider cost must
        # remain in the operator's aggregate daily spend just like the historical dev bypass.
        limits.record_spent(tokens)

    @app.middleware("http")
    async def gate(request: Request, call_next):
        cl = request.headers.get("content-length")
        try:
            length = int(cl) if cl is not None else None
        except ValueError:
            return Response(status_code=400, content="invalid content-length")
        is_replay = replay_enabled and (
            request.url.path.startswith(replay_prefix + "/") or request.url.path == replay_prefix
        )
        if request.url.path == "/api/team/ocr":
            body_limit = OCR_MAX_BODY
        elif request.url.path in ("/api/team/matchup", "/api/team/tune/frontier"):
            body_limit = TEAM_ANALYSIS_MAX_BODY
        elif is_replay:
            body_limit = replay_max_body
        else:
            body_limit = MAX_BODY
        if length is not None and length > body_limit:
            # Drain a bounded oversize before answering so the client can READ this 413 instead of a
            # connection reset (socket closed with the body unread). Absurd bodies are left to reset.
            if length <= 4 * body_limit:
                await request.body()
            return Response(status_code=413, media_type="application/json",
                            content=json.dumps({"error": {"code": "body_too_large", "limit": body_limit}}),
                            headers={"Connection": "close"})
        if length is None and request.method in ("POST", "PUT", "PATCH"):
            return Response(status_code=411, content="length required")
        # Same-origin deployment (§8): when the public origin is configured, refuse
        # cross-site mutations (quota burning via CSRF). Header-less clients (curl) pass —
        # this is an anti-abuse gate, not authentication.
        if public_origin and request.method in ("POST", "PUT", "PATCH", "DELETE"):
            origin = request.headers.get("origin")
            if origin is not None and origin.rstrip("/") != public_origin.rstrip("/"):
                return Response(status_code=403, content="forbidden origin")
        # Mint the anonymous device identity HERE (scoped to the LLM entry points, so static/
        # cache responses never carry a Set-Cookie) and set it on EVERY such response —
        # success OR error. If it were only set on the 200 path, a visitor whose first
        # questions hit 429/503 would never receive a cookie and keep minting fresh device
        # ids (only the IP key would bind).
        new_cookie = None
        request.state.access_kind = "visitor"
        started = time.monotonic()
        logged = access_log is not None and request.url.path in _LOGGED_PATHS
        device = network = None

        def log(status: int, code: str | None = None, key_id: str | None = None) -> None:
            if not logged:
                return
            try:
                access_log.record(
                    access=request.state.access_kind, route=request.url.path,
                    method=request.method, status=status, code=code,
                    key_id=key_id or getattr(request.state, "tester_key_id", None),
                    device=device, network=network,
                    duration_ms=int((time.monotonic() - started) * 1000))
            except Exception:   # the log is for review; it must never fail the request
                traceback.print_exc()

        def refused(status: int, code: str, message: str, key_id: str | None = None) -> Response:
            response = Response(status_code=status, media_type="application/json",
                                content=json.dumps({"detail": _err(code, message)}))
            if new_cookie:
                _set_cookie(response, new_cookie)
            log(status, code, key_id)
            return response

        if request.url.path in _ACCESS_PATHS or is_replay:
            device_id, new_cookie = limits.device_cookie(request.cookies.get(QA_COOKIE))
            request.state.device_id = device_id
            device = device_tag(device_id)
            client_ip = request.client.host if request.client else "unknown"
            network = limits.ip_hash(client_ip)[:12]
            request.state.device_tag = device
            request.state.network_tag = network
            supplied = {
                "dev": request.headers.get("x-pcui-dev-key", ""),
                "tester": request.headers.get("x-pcui-tester-key", ""),
                "smoke": request.headers.get("x-pcui-smoke-key", ""),
            }
            present = [(kind, value) for kind, value in supplied.items() if value]
            if len(present) > 1:
                return refused(400, "ambiguous_access", "multiple access keys supplied")
            if present:
                kind, value = present[0]
                try:
                    if kind == "dev":
                        if not dev_key or not hmac.compare_digest(value, dev_key):
                            raise AccessDenied("invalid dev key")
                    elif kind == "tester":
                        if tester_keys is None:
                            raise AccessDenied("tester key store unavailable")
                        grant = tester_keys.authenticate_tester(value, device_id, network)
                        request.state.tester_key_id = grant.key_id
                    elif not smoke_key or not hmac.compare_digest(value, smoke_key):
                        raise AccessDenied("invalid smoke key")
                except (DeviceMismatch, AccessDenied) as exc:
                    # A refused key is logged against the id it names, as the visitor it still is.
                    named = TOKEN_RE.fullmatch(value) if kind == "tester" else None
                    key_id = named.group(1) if named else None
                    if isinstance(exc, DeviceMismatch):
                        return refused(403, "device_mismatch",
                                       "access key is bound to another device", key_id)
                    return refused(401, "invalid_access_key", "access key is invalid", key_id)
                request.state.access_kind = kind
        response = await call_next(request)
        if new_cookie:
            _set_cookie(response, new_cookie)
        if logged:
            # Logged when the body has been sent, not when it starts: a streamed answer's ending
            # and its real duration are known only then.
            body = response.body_iterator

            async def logged_body():
                try:
                    async for chunk in body:
                        yield chunk
                finally:
                    status, code = getattr(request.state, "outcome", (response.status_code, None))
                    log(status, code)

            response.body_iterator = logged_body()
        return response

    @app.get("/api/health")
    async def health():
        return {"ok": True}

    @app.get("/api/pool")
    async def pool_status(request: Request):
        """Read-only identity-pool summary for the private operations portal.

        Never returns a token: the store keeps only a digest, and `list()` exposes labels,
        budgets and counters. The route is outside `_ACCESS_PATHS`, so it carries no visitor
        credential check of its own — nginx protects it with basic auth and stamps
        `X-PCWEB-Admin`. Requiring that header here means a mis-scoped nginx location fails
        closed instead of publishing the pool.
        """
        if request.headers.get("x-pcweb-admin") != "1":
            raise HTTPException(404, _err("not_found", "not found"))
        if tester_keys is None:
            raise HTTPException(503, _err("pool_unavailable", "tester key store is not configured"))
        keys = tester_keys.list()
        out = {
            "keys": keys,
            "summary": {
                "total": len(keys),
                "deviceBound": sum(1 for key in keys if key["deviceBound"]),
                "todaySpent": sum(key["today"]["spent"] for key in keys),
                "todayReserved": sum(key["today"]["reserved"] for key in keys),
                "totalSpent": sum(key["totalSpent"] for key in keys),
                "withDailyBudget": sum(1 for key in keys if key["dailyTokenBudget"] is not None),
                "withTotalBudget": sum(1 for key in keys if key["totalTokenBudget"] is not None),
            },
            "teamCode": {
                "dailyLimit": limits.cfg.team_code_daily_limit,
                "minuteLimit": limits.cfg.team_code_minute_limit,
            },
        }
        if replay_handles is not None:
            out["replaySessions"] = replay_handles["sessions"].stats()
        if client_users is not None:
            ov = await _in(client_pool, client_users.overview, events_limit=1)
            out["clientUsers"] = {
                "pubkeyFingerprint": client_users.pubkey_fingerprint,
                "policy": ov["policy"],
                "summary": ov["summary"],
            }
        return out

    @app.get("/api/capabilities")
    async def capabilities(request: Request, response: Response):
        """Projection identity plus the capabilities of THIS running API process.

        The static projection deliberately advertises only features that work without a backend.
        A provider-backed deployment adds QA/diagnose/builder at runtime; without this merge the SPA
        hid every main navigation item after Calc even though the endpoints were live. Endpoint
        authorization and quotas remain authoritative — this document only controls visibility.
        """
        if projection_dir is None:
            raise HTTPException(404, _err("not_found", "no projection capabilities"))
        try:
            doc = json.loads(
                (projection_dir / "capabilities.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise HTTPException(503, _err("projection_unavailable",
                                          "projection capabilities unavailable")) from None
        # A release projection records what its deployment can expose, but this handshake describes
        # THIS process. A missing provider/job store must remove stale optional LLM capabilities from
        # the static document instead of leaving visible UI routes whose endpoints only return 503.
        response.headers["Cache-Control"] = "no-store"
        response.headers["Vary"] = "X-PCUI-Dev-Key"
        advertised = [cap for cap in (doc.get("capabilities") or [])
                      if cap not in ("llm.qa", "llm.builder", "team.code", "replay.workbench", "replay.api", "admin.client_users")]
        if "team.validate" not in advertised:
            advertised.append("team.validate")
        if "team.tune" not in advertised:
            advertised.append("team.tune")
        from .. import team_code as _team_code
        if _team_code.is_configured() and "team.code" not in advertised:
            advertised.append("team.code")
        from .. import team_ocr as _team_ocr
        if _team_ocr.is_available() and "team.ocr" not in advertised:
            advertised.append("team.ocr")
        if question_provider is not None:
            for capability in ("llm.qa",):
                if capability not in advertised:
                    advertised.append(capability)
        if provider is not None:
            if jobs is not None and "llm.builder" not in advertised:
                advertised.append("llm.builder")
        if replay_enabled and "replay.api" not in advertised:
            advertised.append("replay.api")
        if client_users is not None and _is_owner_dev_request(request) and "admin.client_users" not in advertised:
            advertised.append("admin.client_users")
        env = dict(doc.get("environment") or {}) if isinstance(doc.get("environment"), dict) else {}
        if not env.get("calcEngineDigest"):
            try:
                manifest = json.loads((projection_dir / "manifest.json").read_text(encoding="utf-8"))
                if isinstance(manifest.get("calcEngineDigest"), str) and manifest["calcEngineDigest"]:
                    env["calcEngineDigest"] = manifest["calcEngineDigest"]
            except (OSError, json.JSONDecodeError):
                pass
        return {**doc, "environment": env, "capabilities": advertised}

    def _quota_for(device_id: str, client_ip: str, device_prefix: str,
                   ip_prefix: str, limit: int) -> dict:
        device_used, _ = limits.usage(f"{device_prefix}:{device_id}", limit)
        ip_used, _ = limits.usage(f"{ip_prefix}:{limits.ip_hash(client_ip)}", limit)
        return {"used": max(device_used, ip_used), "limit": limit}

    @app.get("/api/quota")
    async def quota_status(request: Request):
        # Authorized browser and operational smoke traffic see the same unlimited preflight
        # as their action endpoints; otherwise the SPA would disable actions before sending
        # the credential-bearing request that is already allowed to bypass visitor counts.
        if unmetered or _authorized(request):
            empty = {"used": 0, "limit": 0}
            return {"qa": empty, "diagnose": empty, "builder": empty, "matchup": empty,
                    "tune": empty, "access": "authorized"}
        device_id = getattr(request.state, "device_id", None) or limits.device_cookie(None)[0]
        client_ip = request.client.host if request.client else "unknown"
        return {
            "qa": _quota_for(device_id, client_ip, "d", "i", limits.cfg.daily_limit),
            "diagnose": _quota_for(device_id, client_ip, "td", "ti",
                                   limits.cfg.diagnose_daily_limit),
            "builder": _quota_for(device_id, client_ip, "bd", "bi",
                                   limits.cfg.builder_daily_limit),
            "matchup": _quota_for(device_id, client_ip, "md", "mi",
                                   limits.cfg.matchup_daily_limit),
            "tune": _quota_for(device_id, client_ip, "ud", "ui",
                                limits.cfg.tune_daily_limit),
            "access": "visitor",
        }

    def _qa_owner(request: Request):
        return (getattr(request.state, "device_id", ""), _access_kind(request),
                getattr(request.state, "tester_key_id", None))

    async def _execute_qa(request: Request, body: dict, emit=None):
        lang = body.get("lang")
        if lang not in ("zh", "en", "ja"):
            lang = "zh"
        token = body.get("followup")
        lease: QaLease | dict | None = None
        if token is not None:
            if (
                not isinstance(token, dict)
                or set(token) != {"id", "revision", "question"}
                or not isinstance(token["id"], str)
                or not re.fullmatch(r"[a-f0-9]{48}", token["id"])
                or type(token["revision"]) is not int
                or token["revision"] < 0
                or not isinstance(token["question"], str)
            ):
                raise HTTPException(400, _err("bad_input", "invalid qa follow-up"))
            question = token["question"].strip()
        else:
            question = str(body.get("question", "")).strip()
        if not question:
            raise HTTPException(400, _err("bad_input", "question required"))
        if len(question) > qa.QA_QUESTION_MAX_CHARS:
            raise HTTPException(400, _err("bad_input",
                                          f"question over {qa.QA_QUESTION_MAX_CHARS} chars"))
        if question_provider is None:
            raise HTTPException(503, _err("llm_unavailable", "no LLM provider configured"))

        # device id was minted + set as a cookie by the gate middleware (on every /api/qa
        # response, success or error); fall back defensively if it is somehow absent.
        device_id = getattr(request.state, "device_id", None) or limits.device_cookie(None)[0]
        client_ip = request.client.host if request.client else "unknown"
        current_qa_snapshot = (await _in(det_pool, data_snapshot, pool))["id"]
        if token is not None:
            try:
                lease = qa_contexts.claim(
                    _qa_owner(request),
                    current_qa_snapshot,
                    token,
                    {"question": question, "lang": lang},
                )
                if isinstance(lease, dict):
                    lease["quota"] = (
                        {"used": 0, "limit": 0}
                        if _authorized(request) or unmetered
                        else _quota_for(device_id, client_ip, "d", "i", limits.cfg.daily_limit)
                    )
                    return lease
            except QaContextError as exc:
                if isinstance(lease, QaLease):
                    qa_contexts.release(lease)
                raise HTTPException(409, _err(exc.code, "qa context cannot be continued")) from None

        try:
            ids = [f"d:{device_id}", f"i:{limits.ip_hash(client_ip)}"]
            debug_access = _access_kind(request) in {"dev", "smoke"}
            bypass_limits = _authorized(request) or unmetered
            quota_day: str | None = None
            budget_day: str | None = None
            tester_reservation: TesterReservation | None = None
            if bypass_limits:
                used, limit = 0, 0
                try:
                    tester_reservation = _reserve_authorized(
                        request, limits.cfg.pessimistic_tokens)
                except TesterBudgetExhausted as exc:
                    raise HTTPException(503, _err("tester_budget_exhausted", str(exc)))
                except AccessDenied:
                    raise HTTPException(401, _err("invalid_access_key", "access key was removed"))
            else:
                try:
                    used, limit, quota_day = limits.check_and_consume(ids)
                except RateLimited:
                    raise HTTPException(429, _err("rate_limited", "daily question limit reached"))
                try:
                    budget_day = limits.reserve_budget()
                except BudgetExhausted:
                    limits.refund(ids, quota_day)
                    raise HTTPException(503, _err("budget_exhausted",
                                                  "daily model budget exhausted — try tomorrow"))

            settled = False
            qa_pess = limits.cfg.pessimistic_tokens

            def settle_once(tokens: int = 0, *, refund: bool = False, usage_known: bool = True) -> None:
                """Idempotent single-settlement guard: every QA request settles quota/budget once."""
                nonlocal settled
                if settled:
                    return
                settled = True
                booked = max(tokens, qa_pess) if not usage_known else tokens
                if bypass_limits:
                    _settle_authorized(tester_reservation, booked)
                else:
                    limits.settle_budget(booked, budget_day)
                    if refund:
                        limits.refund(ids, quota_day)

            def fail_cleanup(tokens: int = 0, *, usage_known: bool = True) -> None:
                settle_once(tokens, refund=True, usage_known=usage_known)

            started = time.monotonic()
            acq = asyncio.ensure_future(qa_slots.acquire())
            try:
                done, _pending = await asyncio.wait({acq}, timeout=QA_QUEUE_WAIT)
            except BaseException:
                if acq.done() and not acq.cancelled() and acq.exception() is None:
                    qa_slots.release()
                else:
                    acq.add_done_callback(
                        lambda t: qa_slots.release()
                        if not t.cancelled() and t.exception() is None else None)
                fail_cleanup()
                raise
            if acq not in done:
                acq.add_done_callback(
                    lambda t: qa_slots.release()
                    if not t.cancelled() and t.exception() is None else None)
                fail_cleanup()
                raise HTTPException(429, _err("busy", "too many concurrent questions — retry"))
            prior_messages = lease.state["transcript"] if isinstance(lease, QaLease) else None
            try:
                extra_qa_args = (prior_messages,) if prior_messages is not None else ()
                result = await _in(llm_pool, qa.answer, pool, question_provider, question, lang,
                                   _thread_reporter(emit), _team_code_consumer(request), projection_dir,
                                   *extra_qa_args)
            except LlmUnavailable as e:
                fail_cleanup(getattr(e, "tokens", 0), usage_known=getattr(e, "usage_known", True))
                raise HTTPException(503, _err("llm_unavailable", str(e)))
            except qa.QaFailed as e:
                fail_cleanup(e.tokens, usage_known=getattr(e, "usage_known", True))
                raise HTTPException(502, _err("llm_failed", str(e)))
            except asyncio.CancelledError:
                fail_cleanup()
                raise
            except Exception as e:
                traceback.print_exc()
                fail_cleanup(getattr(e, "tokens", 0), usage_known=getattr(e, "usage_known", True))
                raise HTTPException(500, _err("bad_input", "qa pipeline failed"))
            finally:
                qa_slots.release()

            try:
                post_snapshot = (await _in(det_pool, data_snapshot, pool))["id"]
            except (Exception, asyncio.CancelledError):
                # The provider already ran, but the caller received no answer.
                fail_cleanup(result["tokens"], usage_known=bool(result.get("usageKnown", True)))
                raise
            if isinstance(lease, QaLease) and post_snapshot != lease.state["snapshot"]:
                qa_contexts.discard(lease.id)
                fail_cleanup(result["tokens"], usage_known=bool(result.get("usageKnown", True)))
                raise HTTPException(409, _err("snapshot_changed", "data snapshot changed during follow-up"))

            settle_once(result["tokens"], refund=False, usage_known=bool(result.get("usageKnown", True)))
            turn_grounded = bool(result.get("grounded", result["toolTrace"]))
            transcript = result.get("_transcript") or []
            if isinstance(lease, QaLease):
                base_doc = deepcopy(lease.state["answer"])
                followups = list(base_doc.get("followups") or [])
                followups.append({
                    "question": question,
                    "answer": result["answer"],
                    "toolTrace": result["toolTrace"],
                    "grounded": turn_grounded,
                })
                payload = {
                    **base_doc,
                    "followups": followups,
                    "quota": {"used": used, "limit": limit},
                }
                continuation = qa_contexts.complete(lease, payload, transcript)
                if continuation is not None:
                    payload["continuation"] = continuation
            else:
                payload = {
                    "answer": result["answer"],
                    "toolTrace": result["toolTrace"],
                    "grounded": turn_grounded,
                    "quota": {"used": used, "limit": limit},
                }
                if turn_grounded and post_snapshot == current_qa_snapshot:
                    continuation = qa_contexts.create(_qa_owner(request), post_snapshot, payload, transcript)
                    if continuation is not None:
                        payload["continuation"] = continuation
            if debug_access:
                payload["debug"] = {
                    "promptTokens": result.get("promptTokens", 0),
                    "completionTokens": result.get("completionTokens", 0),
                    "cacheHitTokens": result.get("cacheHitTokens", 0),
                    "llmCalls": result.get("llmCalls", 0),
                    "toolBytes": result.get("toolBytes", 0),
                    "usageKnown": bool(result.get("usageKnown", True)),
                    **({"model": result["model"]} if result.get("model") else {}),
                    "ms": round((time.monotonic() - started) * 1000),
                }
            return payload
        finally:
            if isinstance(lease, QaLease):
                qa_contexts.release(lease)

    @app.post("/api/qa")
    async def qa_endpoint(request: Request, body: dict):
        """A grounded answer costs several tool rounds plus model latency, so it takes the same
        streaming path as the deterministic surfaces (see STREAM_HEARTBEAT)."""
        if not _wants_ndjson(request):
            return await _execute_qa(request, body)
        return _ndjson_stream(lambda emit: _execute_qa(request, body, emit), request)

    # -- team diagnose (deterministic report + optional reading, design §7.5) ---------------
    # Deterministic CPU work gets its own semaphore; an optional reading uses the LLM lane.
    #
    # These two, `deterministic_workers` and `WorkerPool.ONESHOT_LIMIT` all spend ONE budget
    # (design §9.1). On the 2-vCPU host the measured optimum for total deterministic concurrency
    # is 2 — diagnose 1 + matchup/tune 1 is exactly that, so these are calibrated rather than
    # merely cautious. Raise them together with the core count, never in isolation, and
    # re-derive with frontend/bridge/tools/capacity_benchmark.py on the target host.
    diagnose_slots = asyncio.Semaphore(1)
    matchup_slots = asyncio.Semaphore(1)

    def _run_diagnose(text: str, fmt: str, intent: dict) -> dict:
        return run_team_diagnose(pool, text, fmt, intent)

    def _diagnosis_owner(request):
        return (getattr(request.state, "device_id", ""), _access_kind(request),
                getattr(request.state, "tester_key_id", None))

    def _diagnosis_binding(body):
        return _digest({"format": body.get("format"), "text": body.get("text"), "intent": diagnosis_intent(body)})

    async def _execute_team_diagnose(request: Request, body: dict, on_report=None):
        token = body.get("followup")
        lease = None
        if token is not None:
            if not isinstance(token, dict) or set(token)-{"testChange"} != {"id", "revision", "question"} \
                    or not isinstance(token["id"], str) or not re.fullmatch(r"[a-f0-9]{48}", token["id"]) \
                    or type(token["revision"]) is not int or token["revision"] < 0 \
                    or not isinstance(token["question"], str) or not 1 <= len(token["question"].strip()) <= 500 \
                    or ("testChange" in token and type(token["testChange"]) is not bool) \
                    or body.get("explain") is not True:
                raise HTTPException(400, _err("bad_input", "invalid diagnosis follow-up"))
            try:
                lease = diagnosis_contexts.claim(_diagnosis_owner(request), _diagnosis_binding(body), token,
                    {"question": token["question"].strip(), "thinking": bool(body.get("thinking")),
                     "lang": body.get("lang") or "zh", "testChange": token.get("testChange", False)})
                # Validate the data generation before a retry replay or any quota/model work.
                state_report = lease.state["report"] if isinstance(lease, Lease) else lease
                async with diagnose_slots:
                    current_snapshot = await _in(det_pool, data_snapshot, pool)
                if current_snapshot != state_report["analysis"]["snapshot"]:
                    diagnosis_contexts.discard(token["id"])
                    raise ContextError("snapshot_changed")
                if isinstance(lease, dict):
                    device_id = getattr(request.state, "device_id", "")
                    client_ip = request.client.host if request.client else "unknown"
                    lease["quota"] = ({"used": 0, "limit": 0} if _authorized(request) or unmetered else
                                      _quota_for(device_id, client_ip, "td", "ti", limits.cfg.diagnose_daily_limit))
                    return lease
            except ContextError as exc:
                if isinstance(lease, Lease):
                    diagnosis_contexts.release(lease)
                raise HTTPException(409, _err(exc.code, "diagnosis context cannot be continued")) from None
            except ValueError:
                if isinstance(lease, Lease):
                    diagnosis_contexts.release(lease)
                raise HTTPException(400, _err("bad_input", "invalid diagnosis intent")) from None
            except BaseException:
                if isinstance(lease, Lease):
                    diagnosis_contexts.release(lease)
                raise
        try:
            return await _execute_diagnose_turn(request, body, on_report, lease)
        finally:
            if isinstance(lease, Lease):
                diagnosis_contexts.release(lease)

    async def _execute_diagnose_turn(request: Request, body: dict, on_report=None, lease=None):
        fmt = body.get("format")
        text = str(body.get("text") or "")
        lang = body.get("lang") if body.get("lang") in ("zh", "en", "ja") else "zh"
        want_explain = bool(body.get("explain"))
        thinking = bool(body.get("thinking"))
        if fmt not in ("single", "double") or not text.strip() \
                or len(text) > DIAGNOSE_TEXT_MAX:
            raise HTTPException(400, _err("bad_input", "format and team text required"))
        if thinking and not want_explain:
            raise HTTPException(400, _err("bad_input", "thinking requires AI explanation"))
        try:
            intent = diagnosis_intent(body)
        except ValueError:
            raise HTTPException(400, _err("bad_input", "invalid diagnosis intent")) from None
        selected_provider = thinking_provider if thinking else provider
        device_id = getattr(request.state, "device_id", None) or limits.device_cookie(None)[0]
        client_ip = request.client.host if request.client else "unknown"
        ids = [f"td:{device_id}", f"ti:{limits.ip_hash(client_ip)}"]
        cost = 2 if thinking else 1
        bypass_limits = _authorized(request) or unmetered
        quota_day: str | None = None
        if bypass_limits:
            used, limit = 0, 0
        else:
            try:
                used, limit, quota_day = limits.check_and_consume(
                    ids, limits.cfg.diagnose_daily_limit, cost=cost)
            except RateLimited:
                raise HTTPException(429, _err("rate_limited", "daily diagnose limit reached"))
        try:
            if lease is not None:
                report = deepcopy(lease.state["report"])
                for key in ("explanation", "explanationError", "assistance", "continuation", "followups"):
                    report.pop(key, None)
            else:
                text = await _resolve_code_text(request, text, fmt)
                async with diagnose_slots:
                    report = await _in(det_pool, _run_diagnose, text, fmt, intent)
        except DiagnosisInputError:
            if not bypass_limits:
                limits.refund(ids, quota_day, cost=cost)
            raise HTTPException(400, _err("bad_input", "invalid diagnosis member coordinates")) from None
        except ValueError:
            if not bypass_limits:
                limits.refund(ids, quota_day, cost=cost)
            raise HTTPException(400, _err("unparseable", "could not parse a team from the text"))
        except HTTPException:
            if not bypass_limits:
                limits.refund(ids, quota_day, cost=cost)
            raise
        except Exception:
            if not bypass_limits:
                limits.refund(ids, quota_day, cost=cost)
            raise HTTPException(500, _err("bad_input", "diagnose pipeline failed"))
        report["quota"] = {"used": used, "limit": limit}
        if report["analysis"]["status"] == "needs_input":
            if want_explain:
                report["explanationError"] = "needs_input"
                request.state.outcome = (200, "explanation:needs_input")
            if thinking and not bypass_limits:
                limits.refund(ids, quota_day, cost=1)
                report["quota"] = _quota_for(device_id, client_ip, "td", "ti", limit)
            return report
        if not want_explain:
            report["continuation"] = diagnosis_contexts.create(_diagnosis_owner(request), _diagnosis_binding(body), report, {})
            if report["continuation"] is None:
                report.pop("continuation")
            return report
        if on_report is not None and lease is None:
            # The deterministic report is already complete and useful. Stream this immutable
            # snapshot before the optional model call so a thinking-mode visitor can inspect
            # legality, structure and matchups instead of staring at a spinner for another minute.
            # With no explanation there is no second phase: emitting report + done would send the
            # same ~500 KB payload twice and increases the chance of a proxy/client interruption.
            await on_report(report)

        # Optional reading uses the diagnosis allowance, never the separate Q&A allowance.
        explain_reservation = (limits.cfg.diagnose_thinking_pessimistic_tokens if thinking
                               else limits.cfg.diagnose_pessimistic_tokens)
        deadline = time.monotonic() + 300
        loop = asyncio.get_running_loop()

        async def _assist_work(work):
            async with diagnose_slots:
                if time.monotonic() >= deadline:
                    raise AssistToolError("deadline")
                return await _in(det_pool, work)

        def _run_assist_work(work):
            # The blocking model thread waits; the event loop retains the real CPU slot
            # until the deterministic worker finishes (cancelling a Future cannot stop it).
            return asyncio.run_coroutine_threadsafe(_assist_work(work), loop).result()

        previous_report = lease.state["report"] if lease else {}
        previous_turns = [previous_report, *(previous_report.get("followups") or [])] if lease else []
        executor = TeamAssist(pool, report, projection_dir=projection_dir,
            run_heavy=_run_assist_work, deadline=deadline,
            read_cache=lease.state["reads"] if lease else None,
            previous_actions=[card for turn in previous_turns for card in (turn.get("assistance") or {}).get("actions") or []],
            question=body["followup"]["question"].strip() if lease else "",
            previous_questions=[turn["question"] for turn in previous_turns if turn.get("question")],
            allow_test=body["followup"].get("testChange", False) if lease else True)

        def _verify_snapshot() -> bool:
            try:
                executor.check_snapshot()
                return True
            except AssistToolError as exc:
                executor.actions.clear()
                executor.tunings.clear()
                executor.notes.clear()
                report.pop("explanation", None)
                report["explanationError"] = exc.code
                if "assistance" in report:
                    report["assistance"] = executor.public_result()
                if lease:
                    diagnosis_contexts.discard(lease.id)
                return False

        def _finish_reading(retain: bool | None = None):
            if retain is None:
                retain = _verify_snapshot()
            if lease:
                result = deepcopy(previous_report)
                result.pop("continuation", None)
                result["quota"] = report["quota"]
                result["followups"] = [*(result.get("followups") or []), {
                    "question": executor.question, "thinking": thinking,
                    **{key: report[key] for key in ("explanation", "explanationError", "assistance") if key in report}}]
                continuation = diagnosis_contexts.complete(lease, result, executor.export_reads()) if retain else None
            else:
                result = report
                continuation = diagnosis_contexts.create(_diagnosis_owner(request), _diagnosis_binding(body),
                                                         result, executor.export_reads()) if retain else None
            if continuation is not None:
                result["continuation"] = continuation
            exp_err = report.get("explanationError")
            if exp_err:
                failure_kind = (executor.metrics or {}).get("failure")
                code_tag = f"explanation:{exp_err}:{failure_kind}" if failure_kind and failure_kind != exp_err else f"explanation:{exp_err}"
                request.state.outcome = (200, code_tag)
            return result

        def _unanswered_followup() -> None:
            """A follow-up exists for its answer. Failing without any new host work (a test or a fresh
            tuning) it consumes neither the turn nor the visitor's allowance: the lease is released
            unadvanced and the page keeps the question for a retry."""
            code = report.get("explanationError")
            fresh = executor.actions or any(t["tool"] == "tune_member" and t["status"] == "done"
                                            and not t.get("cacheHit") for t in executor.trace)
            if lease is None or not code or fresh:
                return
            if not bypass_limits:
                limits.refund(ids, quota_day, cost=cost)
            status = (503 if code in ("budget_exhausted", "llm_unavailable", "tester_budget_exhausted")
                      else 401 if code == "access_revoked" else 502)
            raise HTTPException(status, _err(code, "the follow-up was not answered and was not counted"))

        def _settled_spend(known_tokens: int) -> int:
            # Missing upstream usage is UNKNOWN. Conservatively book the reservation in
            # the safety budget, without reporting that estimate as measured token usage.
            return max(known_tokens, explain_reservation) if executor.metrics.get("usageUnknown") else known_tokens

        if want_explain and selected_provider is not None:
            if bypass_limits:
                tester_reservation: TesterReservation | None = None
                auth_settled = False

                def _settle_auth_once(known_tokens: int) -> None:
                    nonlocal auth_settled
                    if auth_settled:
                        return
                    auth_settled = True
                    _settle_authorized(tester_reservation, _settled_spend(known_tokens))

                try:
                    tester_reservation = _reserve_authorized(request, explain_reservation)
                    async with qa_slots:
                        explanation, tokens = await _in(
                            llm_pool, qa.explain_diagnose, selected_provider, report, lang, executor)
                    _settle_auth_once(tokens)
                    report["explanation"] = explanation
                except TesterBudgetExhausted:
                    report["explanationError"] = "tester_budget_exhausted"
                except AccessDenied:
                    report["explanationError"] = "access_revoked"
                except asyncio.CancelledError:
                    _settle_auth_once(0)
                    raise
                except LlmUnavailable as e:
                    _settle_auth_once(getattr(e, "tokens", 0))
                    report["explanationError"] = "llm_unavailable"
                except Exception as e:
                    _settle_auth_once(getattr(e, "tokens", 0))
                    report["explanationError"] = "llm_failed"
                _unanswered_followup()
                report["assistance"] = executor.public_result()
                return _finish_reading()
            budget_day: str | None = None
            budget_settled = False

            def _settle_visitor_once(known_tokens: int) -> None:
                nonlocal budget_settled
                if budget_settled or budget_day is None:
                    return
                budget_settled = True
                limits.settle_budget(_settled_spend(known_tokens), budget_day, explain_reservation)

            try:
                budget_day = limits.reserve_budget(explain_reservation)
                async with qa_slots:
                    explanation, tokens = await _in(
                        llm_pool, qa.explain_diagnose, selected_provider, report, lang, executor)
                _settle_visitor_once(tokens)
                report["explanation"] = explanation
            except BudgetExhausted:
                report["explanationError"] = "budget_exhausted"
            except asyncio.CancelledError:
                _settle_visitor_once(0)
                raise
            except LlmUnavailable as e:
                _settle_visitor_once(getattr(e, "tokens", 0))
                report["explanationError"] = "llm_unavailable"
            except Exception as e:
                _settle_visitor_once(getattr(e, "tokens", 0))
                report["explanationError"] = "llm_failed"
        elif want_explain:
            report["explanationError"] = "llm_unavailable"
        _unanswered_followup()
        if executor.trace or executor.metrics:
            report["assistance"] = executor.public_result()
        retain = _verify_snapshot()
        if report.get("explanationError") and thinking and not bypass_limits:
            # The ordinary deterministic diagnosis was delivered; return only the extra
            # thinking unit when the enhanced reading itself failed.
            limits.refund(ids, quota_day, cost=1)
            report["quota"] = _quota_for(device_id, client_ip, "td", "ti", limit)
        return _finish_reading(retain=retain)

    @app.post("/api/team/diagnose")
    async def team_diagnose(request: Request, body: dict):
        if not _wants_ndjson(request):
            return await _execute_team_diagnose(request, body)
        return _ndjson_stream(lambda emit: _execute_team_diagnose(
            request, body, lambda report: emit({"type": "report", "report": report})), request)

    async def _execute_actual_matchup(request: Request, body: dict):
        """Actual registered sets vs top-K usage targets (deterministic; no LLM quota)."""
        if (isinstance(body.get("text"), str) and body.get("team") is None
                and body.get("format") in ("single", "double")):
            body = {**body, "text": await _resolve_code_text(request, body["text"], body["format"])}
        if (isinstance(body.get("opponentsText"), str) and body.get("opponents") is None
                and body.get("format") in ("single", "double")):
            body = {**body, "opponentsText": await _resolve_code_text(request, body["opponentsText"], body["format"])}
        acquire = asyncio.ensure_future(matchup_slots.acquire())
        done, _pending = await asyncio.wait({acquire}, timeout=MATCHUP_QUEUE_WAIT)
        if acquire not in done:
            acquire.add_done_callback(
                lambda task: matchup_slots.release()
                if not task.cancelled() and task.exception() is None else None)
            raise HTTPException(429, _err("busy", "matchup calculator is busy — retry"))
        device_id = getattr(request.state, "device_id", None) or limits.device_cookie(None)[0]
        client_ip = request.client.host if request.client else "unknown"
        ids = [f"md:{device_id}", f"mi:{limits.ip_hash(client_ip)}"]
        bypass_limits = _authorized(request) or unmetered
        quota_day: str | None = None
        quota_cost = 0

        def consume_workload(member_count: int, top_k: int) -> None:
            nonlocal quota_day, quota_cost
            quota_cost = max(1, (member_count * top_k + MATCHUP_WORK_UNIT_PAIRS - 1)
                             // MATCHUP_WORK_UNIT_PAIRS)
            _used, _limit, quota_day = limits.check_and_consume(
                ids, limits.cfg.matchup_daily_limit, cost=quota_cost)

        try:
            try:
                return await _in(
                    det_pool, run_actual_matchup, pool, body,
                    None if bypass_limits else consume_workload)
            except RateLimited:
                raise HTTPException(429, _err("rate_limited",
                                              "daily matchup workload limit reached"))
            except MatchupInputError as exc:
                if not bypass_limits and quota_cost:
                    limits.refund(ids, quota_day, cost=quota_cost)
                raise HTTPException(400, exc.detail()) from exc
            except HTTPException:
                if not bypass_limits and quota_cost:
                    limits.refund(ids, quota_day, cost=quota_cost)
                raise
            except Exception as exc:
                if not bypass_limits and quota_cost:
                    limits.refund(ids, quota_day, cost=quota_cost)
                raise HTTPException(500, _err("calculation_failed",
                                              "actual matchup calculation failed")) from exc
        finally:
            matchup_slots.release()

    async def _resolve_code_text(request: Request, text: str, fmt: str):
        import re
        if len(text) > 64 or not re.fullmatch(r"[A-Za-z0-9]{10}", re.sub(r"\s+", "", text)):
            return text
        return await _execute_team_code(request, {"code": text, "format": fmt}, from_text=True)

    def _team_code_consumer(request: Request):
        from ..team_code import skill
        device_id = getattr(request.state, "device_id", None) or limits.device_cookie(None)[0]
        client_ip = request.client.host if request.client else "unknown"
        ids = [f"d:{device_id}", f"i:{limits.ip_hash(client_ip)}"]
        consumed=False
        def consume():
            nonlocal consumed
            if consumed:
                return
            if not (_authorized(request) or unmetered):
                try:
                    limits.consume_team_code(ids)
                except RateLimited:
                    raise skill().TeamCodeError('rate_limited') from None
            consumed=True
        return consume

    async def _execute_team_code(request: Request, body: dict, from_text=False):
        from ..team_code import resolve, resolve_text
        consume=_team_code_consumer(request)
        if code_slots.locked():
            raise HTTPException(429, _err("busy", "Team-code import is temporarily unavailable."))
        async with code_slots:
            future = (_in(code_pool, resolve_text, body["code"], body["format"], consume) if from_text
                      else _in(code_pool, resolve, body, consume))
            # Disconnects do not release a running network operation's capacity early.
            try:
                return await asyncio.shield(future)
            except asyncio.CancelledError:
                await future
                raise

    @app.post("/api/team/code", include_in_schema=False)
    async def team_code_import(request: Request, body: dict):
        if not _wants_ndjson(request):
            return await _execute_team_code(request, body)
        return _ndjson_stream(lambda _emit: _execute_team_code(request, body), request)

    def _team_ocr_consumer(request: Request):
        from ..team_ocr import skill
        device_id = getattr(request.state, "device_id", None) or limits.device_cookie(None)[0]
        client_ip = request.client.host if request.client else "unknown"
        ids = [f"d:{device_id}", f"i:{limits.ip_hash(client_ip)}"]
        consumed = False

        def consume():
            nonlocal consumed
            if consumed:
                return
            if not (_authorized(request) or unmetered):
                try:
                    limits.consume_team_ocr(ids)
                except RateLimited:
                    raise skill().TeamOcrError("rate_limited") from None
            consumed = True

        return consume

    async def _execute_team_ocr(request: Request, body: dict, emit=None):
        from ..team_ocr import resolve
        consume = _team_ocr_consumer(request)
        if ocr_slots.locked():
            raise HTTPException(429, _err("busy", "图片识别服务繁忙，请稍后再试"))
        reporter = _thread_reporter(emit)
        on_stage = (lambda stage: reporter({"stage": stage})) if reporter is not None else None
        async with ocr_slots:
            future = _in(ocr_pool, resolve, body, consume, on_stage, limits.record_spent)
            try:
                return await asyncio.shield(future)
            except asyncio.CancelledError:
                await future
                raise

    @app.post("/api/team/ocr", include_in_schema=False)
    async def team_ocr_import(request: Request, body: dict):
        if not _wants_ndjson(request):
            return await _execute_team_ocr(request, body)
        return _ndjson_stream(lambda emit: _execute_team_ocr(request, body, emit), request)

    @app.post("/api/team/matchup")
    async def actual_team_matchup(request: Request, body: dict):
        if not _wants_ndjson(request):
            return await _execute_actual_matchup(request, body)
        return _ndjson_stream(lambda _emit: _execute_actual_matchup(request, body), request)

    async def _execute_team_tune(request: Request, body: dict):
        """Authoritative SP cliff cards, metered per explicit benchmark and never by LLM quota."""
        acquire = asyncio.ensure_future(matchup_slots.acquire())
        done, _pending = await asyncio.wait({acquire}, timeout=TUNE_QUEUE_WAIT)
        if acquire not in done:
            acquire.add_done_callback(
                lambda task: matchup_slots.release()
                if not task.cancelled() and task.exception() is None else None)
            raise HTTPException(429, _err("busy", "tune calculator is busy — retry"))
        device_id = getattr(request.state, "device_id", None) or limits.device_cookie(None)[0]
        client_ip = request.client.host if request.client else "unknown"
        ids = [f"ud:{device_id}", f"ui:{limits.ip_hash(client_ip)}"]
        bypass_limits = _authorized(request) or unmetered
        quota_day: str | None = None
        quota_cost = 0

        def consume_workload(benchmark_count: int) -> None:
            nonlocal quota_day, quota_cost
            quota_cost = benchmark_count
            _used, _limit, quota_day = limits.check_and_consume(
                ids, limits.cfg.tune_daily_limit, cost=quota_cost)

        try:
            try:
                result = await _in(
                    det_pool, run_team_tune, pool, body,
                    None if bypass_limits else consume_workload)
                used, limit = ((0, 0) if bypass_limits else
                               limits.usage(ids[0], limits.cfg.tune_daily_limit))
                return {**result, "quota": {"used": used, "limit": limit}}
            except RateLimited:
                raise HTTPException(429, _err("rate_limited",
                                              "daily tune workload limit reached"))
            except TuneInputError as exc:
                if not bypass_limits and quota_cost:
                    limits.refund(ids, quota_day, cost=quota_cost)
                raise HTTPException(400, _err("bad_input", str(exc))) from exc
            except Exception as exc:
                if not bypass_limits and quota_cost:
                    limits.refund(ids, quota_day, cost=quota_cost)
                raise HTTPException(500, _err("calculation_failed",
                                              "team tune calculation failed")) from exc
        finally:
            matchup_slots.release()

    @app.post("/api/team/tune")
    async def team_tune(request: Request, body: dict):
        if not _wants_ndjson(request):
            return await _execute_team_tune(request, body)
        return _ndjson_stream(lambda _emit: _execute_team_tune(request, body), request)

    async def _execute_team_tune_frontier(request: Request, body: dict):
        """66-SP decomposable Pareto frontier scan, metered on the deterministic tune lane."""
        acquire = asyncio.ensure_future(matchup_slots.acquire())
        done, _pending = await asyncio.wait({acquire}, timeout=TUNE_QUEUE_WAIT)
        if acquire not in done:
            acquire.add_done_callback(
                lambda task: matchup_slots.release()
                if not task.cancelled() and task.exception() is None else None)
            raise HTTPException(429, _err("busy", "tune calculator is busy — retry"))
        device_id = getattr(request.state, "device_id", None) or limits.device_cookie(None)[0]
        client_ip = request.client.host if request.client else "unknown"
        ids = [f"ud:{device_id}", f"ui:{limits.ip_hash(client_ip)}"]
        bypass_limits = _authorized(request) or unmetered
        quota_day: str | None = None
        quota_cost = 0

        def consume_workload(units: int) -> None:
            nonlocal quota_day, quota_cost
            quota_cost = units
            _used, _limit, quota_day = limits.check_and_consume(
                ids, limits.cfg.tune_daily_limit, cost=quota_cost)

        try:
            try:
                result = await _in(
                    det_pool, run_team_tune_frontier, pool, body,
                    None if bypass_limits else consume_workload)
                used, limit = ((0, 0) if bypass_limits else
                               limits.usage(ids[0], limits.cfg.tune_daily_limit))
                return {**result, "quota": {"used": used, "limit": limit}}
            except RateLimited:
                raise HTTPException(429, _err("rate_limited",
                                              "daily tune workload limit reached"))
            except TuneInputError as exc:
                if not bypass_limits and quota_cost:
                    limits.refund(ids, quota_day, cost=quota_cost)
                raise HTTPException(400, _err("bad_input", str(exc))) from exc
            except Exception as exc:
                if not bypass_limits and quota_cost:
                    limits.refund(ids, quota_day, cost=quota_cost)
                raise HTTPException(500, _err("calculation_failed",
                                              "team tune frontier calculation failed")) from exc
        finally:
            matchup_slots.release()

    @app.post("/api/team/tune/frontier")
    async def team_tune_frontier(request: Request, body: dict):
        if not _wants_ndjson(request):
            return await _execute_team_tune_frontier(request, body)
        return _ndjson_stream(lambda _emit: _execute_team_tune_frontier(request, body), request)

    # -- builder wizard (llm.builder, design §7.3) -----------------------------------------

    def _clean_list(raw, cap: int) -> list[str] | None:
        """A list of short names, or None on shape/arg-safety violations (leading '-' would
        reach the resolver argv as a flag)."""
        if raw is None:
            return []
        if not isinstance(raw, list) or len(raw) > cap:
            return None
        out = []
        for v in raw:
            name = str(v).strip()[:100]
            if not name or name.startswith("-"):
                return None
            out.append(name)
        return out

    def _resolve_species(names: list[str]) -> dict[str, str]:
        """name -> canonical for the resolved subset (misses simply absent). Runs in a
        worker thread (resident dex worker). An approximate (fuzzy) reading is a miss here:
        a build constraint must never silently become another species (Gastrodon -> Bastiodon)."""
        if not names:
            return {}
        doc = pool.request_json("dex", ["resolve", *names[:60], "--format", "json",
                                        "--kind", "pokemon"], timeout=30.0)
        out: dict[str, str] = {}
        for entry in doc if isinstance(doc, list) else []:
            if isinstance(entry, dict) and entry.get("ok") and entry.get("canonical")                     and entry.get("match_type") != "fuzzy":
                out[str(entry.get("query"))] = str(entry["canonical"])
        return out

    @app.post("/api/builder")
    async def builder_start(request: Request, body: dict):
        thinking = bool(body.get("thinking"))
        # Assembly stays on the ordinary provider; thinking mode writes the final explanation
        # (ASSIST_PLAN §4.7: multi-candidate builds close the loop in plain mode).
        explain_provider = thinking_provider if thinking else None
        selected_provider = provider if provider is not None else explain_provider
        if selected_provider is None or (thinking and explain_provider is None) or jobs is None:
            raise HTTPException(503, _err("llm_unavailable", "builder backend not configured"))
        fmt = body.get("format")
        posture = body.get("posture")
        if fmt not in ("single", "double") or posture not in ("offense", "balance", "defense"):
            raise HTTPException(400, _err("bad_input", "format/posture required"))
        anchor_raw = str(body.get("anchor") or "").strip()[:100]
        if anchor_raw.startswith("-"):
            raise HTTPException(400, _err("bad_input", "bad anchor"))
        owned = _clean_list(body.get("owned"), 30)
        avoid = _clean_list(body.get("avoid"), 10)
        wants = body.get("wants") or []
        # Bound + dedup server-side: the UI offers 8 fixed tactics, but a hand-rolled client
        # could POST a list with thousands of duplicate tokens to bloat the prompt context
        # and burn extra budget (audit 2026-07-16). Cap at the vocabulary size, then dedup.
        if owned is None or avoid is None or not isinstance(wants, list) \
                or len(wants) > len(BUILDER_TACTICS) \
                or any(t not in BUILDER_TACTICS for t in wants):
            raise HTTPException(400, _err("bad_input", "bad owned/avoid/wants"))
        wants = list(dict.fromkeys(wants))      # order-preserving dedup
        goal = body.get("goal") or ""
        if not isinstance(goal, str) or len(goal) > builder.GOAL_MAX_CHARS:
            raise HTTPException(400, _err("bad_input", "bad goal"))
        seen = await _in(det_pool, builder.shown_teams, body.get("seen"))
        if seen is None:
            raise HTTPException(400, _err("bad_input", "bad seen"))

        # Resolve every species input up front — an unresolvable name is the VISITOR's to fix
        # (400 with the misses), never something to silently drop from their constraints.
        pending = ([anchor_raw] if anchor_raw else []) + owned + avoid
        resolved = await _in(det_pool, _resolve_species, pending) if pending else {}
        misses = [n for n in pending if n not in resolved]
        if misses:
            raise HTTPException(400, _err("unresolved_names", ", ".join(misses[:10])))
        debug_access = _access_kind(request) in {"dev", "smoke"}
        req_candidates = builder.BUILDER_CANDIDATES
        req_seed: int | None = None
        if debug_access:
            if "candidates" in body and body["candidates"] is not None:
                raw_cands = body["candidates"]
                if type(raw_cands) is not int or not 1 <= raw_cands <= len(builder.CANDIDATE_LABELS):
                    raise HTTPException(400, _err("bad_input", "bad candidates"))
                req_candidates = raw_cands
            if "seed" in body and body["seed"] is not None:
                raw_seed = body["seed"]
                if type(raw_seed) is not int:
                    raise HTTPException(400, _err("bad_input", "bad seed"))
                req_seed = raw_seed
        anchor = resolved.get(anchor_raw) if anchor_raw else None
        form = builder.BuilderForm(
            format=fmt, anchor=anchor,
            anchor_is_mega=bool(anchor and anchor.startswith("Mega ")),
            posture=posture,
            owned=[resolved[n] for n in owned],
            avoid=[resolved[n] for n in avoid],
            wants=[str(t) for t in wants],
            lang=body.get("lang") if body.get("lang") in ("zh", "en", "ja") else "zh",
            goal=goal.strip(),
            candidates=req_candidates,
            seen=seen,
            seed=req_seed,
        )
        if anchor and anchor in form.avoid:
            raise HTTPException(400, _err("bad_input", "anchor is in the avoid list"))
        if anchor and form.owned and anchor not in form.owned:
            form.owned.append(anchor)      # a locked anchor is implicitly available

        device_id = getattr(request.state, "device_id", None) or limits.device_cookie(None)[0]
        client_ip = request.client.host if request.client else "unknown"
        # Distinct identity prefix = a separate daily counter from QA (same table/expiry).
        ids = [f"bd:{device_id}", f"bi:{limits.ip_hash(client_ip)}"]
        cost = 2 if thinking else 1
        bypass_limits = _authorized(request) or unmetered
        pess = limits.cfg.builder_pessimistic_tokens
        quota_day: str | None = None
        budget_day: str | None = None
        tester_reservation: TesterReservation | None = None
        # The day's model budget is spent: the visitor still gets the deterministic front half
        # (frame + grounding) as a preview, counted as one ordinary build (roadmap §1.8).
        preview_only = False
        if bypass_limits:
            used, limit = 0, 0
            try:
                tester_reservation = _reserve_authorized(request, pess)
            except TesterBudgetExhausted as exc:
                raise HTTPException(503, _err("tester_budget_exhausted", str(exc)))
            except AccessDenied:
                raise HTTPException(401, _err("invalid_access_key", "access key was removed"))
        else:
            try:
                used, limit, quota_day = limits.check_and_consume(
                    ids, limits.cfg.builder_daily_limit, cost=cost)
            except RateLimited:
                raise HTTPException(429, _err("rate_limited", "daily build limit reached"))
            try:
                budget_day = limits.reserve_budget(pess)
            except BudgetExhausted:
                preview_only = True
                if cost > 1:
                    limits.refund(ids, quota_day, cost=cost - 1)
                    used, cost = used - (cost - 1), 1

        settled = False

        def settle_once(tokens: int = 0, *, refund: bool = False, usage_known: bool = True) -> None:
            """Idempotent single-settlement guard: every builder job settles quota/budget once.
            When upstream usage is unknown (non-preview), conservatively book the pessimistic
            reservation in the safety budget without fabricating measured usage in debug payloads."""
            nonlocal settled
            if settled:
                return
            settled = True
            booked = max(tokens, pess) if (not usage_known and not preview_only) else tokens
            if bypass_limits:
                _settle_authorized(tester_reservation, booked)
            elif preview_only:
                if refund:
                    limits.refund(ids, quota_day, cost=cost)
            else:
                limits.settle_budget(booked, budget_day, pess)
                if refund:
                    limits.refund(ids, quota_day, cost=cost)

        def fail_cleanup(tokens: int = 0, *, usage_known: bool = True) -> None:
            settle_once(tokens, refund=True, usage_known=usage_known)

        try:
            jobs.sweep()
            if jobs.queued_count() >= BUILDER_QUEUE_CAP:
                fail_cleanup()
                raise HTTPException(429, _err("busy", "build queue is full — retry later"))
            job_id = jobs.create()
        except HTTPException:
            raise
        except BaseException:
            fail_cleanup()
            raise
        submitted_at = time.monotonic()
        # Pin pipeline switches & snapshot identity at job acceptance so queued/in-flight jobs
        # never mix legacy and v2 paths mid-run (refactoring-plan R4 step 2).
        pinned_pipeline = builder.resolve_builder_pipeline()
        pinned_snapshot = builder.pinned_snapshot_identity()
        log_access = _access_kind(request)
        log_key_id = getattr(request.state, "tester_key_id", None)
        log_device = getattr(request.state, "device_tag", None)
        log_network = getattr(request.state, "network_tag", None)

        logged_terminal = False

        def log_job_terminal(status_code: int, code: str) -> None:
            nonlocal logged_terminal
            if logged_terminal or access_log is None:
                return
            logged_terminal = True
            try:
                access_log.record(
                    access=log_access, route="/api/builder/job", method="JOB",
                    status=status_code, code=f"{code}:job={job_id[:8]}", key_id=log_key_id,
                    device=log_device, network=log_network,
                    duration_ms=int((time.monotonic() - submitted_at) * 1000))
            except Exception:
                traceback.print_exc()

        async def run() -> None:
            try:
                async with builder_slots:
                    jobs.set_running(job_id)

                    def progress(gate: str, status: str, detail: dict | None = None,
                                 raw: dict | None = None) -> None:
                        jobs.set_gate(job_id, gate, status, detail, raw)
                    def _accepted_kwargs(fn: Any, candidates: dict[str, Any]) -> dict[str, Any]:
                        params = inspect.signature(fn).parameters
                        accepts_var_kw = any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                        )
                        if accepts_var_kw:
                            return dict(candidates)
                        return {k: v for k, v in candidates.items() if k in params}

                    if preview_only:
                        try:
                            preview_kw = _accepted_kwargs(builder.preview, {
                                "pipeline": pinned_pipeline["mode"],
                                "dedup_fetch": pinned_pipeline["dedupFetch"],
                                "snapshot_identity": pinned_snapshot,
                            })
                            preview = await _in(
                                builder_pool, builder.preview, pool, form, progress, **preview_kw,
                            )
                        except builder.BuilderFailed as e:
                            fail_cleanup()
                            jobs.fail(job_id, e.code)
                            log_job_terminal(504 if e.code == "deadline" else 502, f"preview_failed:{e.code}")
                        except Exception:
                            traceback.print_exc()
                            fail_cleanup()
                            jobs.fail(job_id, "internal")
                            log_job_terminal(500, "preview_failed:internal")
                        else:
                            settle_once(0, refund=False)
                            jobs.finish_preview(job_id, preview)
                            log_job_terminal(200, "preview_only")
                        return
                    try:
                        build_kw = _accepted_kwargs(builder.build, {
                            "pipeline": pinned_pipeline["mode"],
                            "dedup_fetch": pinned_pipeline["dedupFetch"],
                            "snapshot_identity": pinned_snapshot,
                        })
                        result = await _in(
                            builder_pool, builder.build, pool, selected_provider, form, progress,
                            projection_dir, explain_provider, **build_kw,
                        )
                    except LlmUnavailable as e:
                        fail_cleanup(getattr(e, "tokens", 0), usage_known=getattr(e, "usage_known", True))
                        jobs.fail(job_id, "llm_unavailable")
                        log_job_terminal(503, "failed:llm_unavailable")
                    except builder.BuilderFailed as e:
                        fail_cleanup(e.tokens, usage_known=getattr(e, "usage_known", True))
                        jobs.fail(job_id, e.code)
                        log_job_terminal(504 if e.code == "deadline" else 502, f"failed:{e.code}")
                    except Exception as e:
                        # "internal" is all the CLIENT may learn (a traceback can echo prompt or
                        # config fragments), but swallowing it entirely left operators with a job
                        # marked failed and no cause anywhere — the reason this class of fault took
                        # a manual repro to diagnose twice. Log it where the operator already looks.
                        traceback.print_exc()
                        fail_cleanup(getattr(e, "tokens", 0), usage_known=getattr(e, "usage_known", True))
                        jobs.fail(job_id, "internal")
                        log_job_terminal(500, "failed:internal")
                    else:
                        settle_once(result["tokens"], refund=False, usage_known=bool(result.get("usageKnown", True)))
                        payload = {k: result[k] for k in
                                   ("team", "legality", "audit", "checkpointDecisions",
                                    "assumptions", "slateTopK", "repaired", "worstMatchup",
                                    "rationale", "rationaleDegraded", "fixes", "libraryOverlap",
                                    "threats", "matchupThreats", "matchupSkipped", "megaCount",
                                    "candidates", "comparison", "goal",
                                    "droppedCandidates", "droppedReasons")
                             if k in result}
                        req_cands = int(result.get("requestedCandidates") or max(1, min(form.candidates, len(builder.CANDIDATE_LABELS))))
                        del_cands = int(result.get("deliveredCandidates") or (len(result.get("candidates") or []) if result.get("candidates") else 1))
                        if debug_access:
                            payload["debug"] = {
                                "tokens": result["tokens"],
                                "promptTokens": result.get("promptTokens", 0),
                                "completionTokens": result.get("completionTokens", 0),
                                "cacheHitTokens": result.get("cacheHitTokens", 0),
                                "llmCalls": result.get("llmCalls", 0),
                                "usageKnown": bool(result.get("usageKnown", True)),
                                **({"model": result["model"]} if result.get("model") else {}),
                                "requestedCandidates": req_cands,
                                "deliveredCandidates": del_cands,
                                **{k: result[k] for k in ("rationaleGate", "rationaleGateDetail",
                                                          "rationaleSalvaged", "variation", "pipeline") if k in result},
                            }
                        jobs.finish(job_id, payload)
                        if del_cands < req_cands:
                            term_code = "partial"
                        elif result.get("rationaleDegraded"):
                            term_code = "degraded"
                        else:
                            term_code = "done"
                        log_job_terminal(200, term_code)
            except asyncio.CancelledError:
                # Handles cancellation both while queued on builder_slots and mid-build.
                fail_cleanup()
                jobs.fail(job_id, "cancelled")
                log_job_terminal(499, "cancelled")
                raise

        request.state.outcome = (200, f"preview_queued:job={job_id[:8]}" if preview_only else f"queued:job={job_id[:8]}")

        try:
            task = asyncio.get_running_loop().create_task(run())
        except BaseException:
            fail_cleanup()
            jobs.fail(job_id, "internal")
            log_job_terminal(500, "failed:internal")
            raise
        builder_tasks.add(task)
        task.add_done_callback(builder_tasks.discard)
        snap = jobs.snapshot(job_id) or {"queuePosition": 0}
        return {"jobId": job_id, "queuePosition": snap["queuePosition"],
                "quota": {"used": used, "limit": limit},
                "mode": "preview" if preview_only else "build"}

    @app.get("/api/builder/jobs/{job_id}")
    async def builder_job(job_id: str):
        snap = jobs.snapshot(job_id) if jobs is not None else None
        if snap is None:
            raise HTTPException(404, _err("not_found", "unknown or expired job"))
        return snap

    @app.get("/api/builder/jobs/{job_id}/events")
    async def builder_job_events(job_id: str):
        snap = jobs.snapshot(job_id) if jobs is not None else None
        if snap is None:
            raise HTTPException(404, _err("not_found", "unknown or expired job"))
        q: asyncio.Queue = asyncio.Queue()
        job_subs.setdefault(job_id, set()).add(q)

        async def stream():
            try:
                current = snap
                while True:
                    yield f"data: {json.dumps(current, ensure_ascii=False)}\n\n"
                    if current["status"] in ("done", "failed"):
                        return
                    try:
                        await asyncio.wait_for(q.get(), timeout=STREAM_HEARTBEAT)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"     # keepalive through every proxy in the path
                        continue
                    nxt = jobs.snapshot(job_id)
                    if nxt is None:
                        return
                    current = nxt
            finally:
                subs = job_subs.get(job_id)
                if subs is not None:
                    subs.discard(q)
                    if not subs:
                        job_subs.pop(job_id, None)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"X-Accel-Buffering": "no",
                                          "Cache-Control": "no-store"})

    @app.on_event("startup")
    async def _capture_loop() -> None:
        loop = asyncio.get_running_loop()
        loop_ref["loop"] = loop
        # Pin the default executor too. Everything on a request path now names its lane
        # explicitly, so this only carries the maintenance calls (idle reaping, shutdown) —
        # but leaving it implicit would silently reintroduce a cpu_count-derived pool whose
        # size nobody chose.
        loop.set_default_executor(
            ThreadPoolExecutor(max_workers=2, thread_name_prefix="pcui-maint"))

        async def sweep_contexts():
            while True:
                await asyncio.sleep(60)
                diagnosis_contexts.prune()
                qa_contexts.prune()
        context_maintenance["task"] = asyncio.create_task(sweep_contexts())

    @app.on_event("shutdown")
    async def _stop_lanes() -> None:
        task = context_maintenance.get("task")
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        diagnosis_contexts.clear()
        qa_contexts.clear()
        if replay_handles is not None:
            replay_handles["sessions"].clear()
        # Do not wait: a lane may be holding a 420 s builder or a 240 s matchup, and shutdown
        # must not block on it. The owned subprocesses are reaped by `pool.shutdown` below.
        for lane in (llm_pool, det_pool, builder_pool, code_pool, ocr_pool, client_pool):
            lane.shutdown(wait=False, cancel_futures=True)
        if replay_handles is not None and replay_handles.get("pool") is not None:
            replay_handles["pool"].shutdown(wait=False, cancel_futures=True)

    # Optional static hosting: production puts Nginx in front (§8) — these mounts give the
    # SAME layout locally so the online runtime is testable end-to-end before a VPS exists.
    # A packaged release uses only deployment-scoped immutable paths. The fallback aliases are
    # retained for ad-hoc source-tree development, where no release identity is available.
    if deployment_id is not None and not _DEPLOYMENT_ID_RE.fullmatch(deployment_id):
        raise ValueError(f"invalid deployment id: {deployment_id!r}")
    release_prefix = f"/releases/{deployment_id}" if deployment_id else None
    projection_base = f"{release_prefix}/projection" if release_prefix else "/projection"
    # A `local-*` id is the SOURCE-TREE projection (capabilities.assemble derives it whenever no
    # release binds a real one), and it is paired with the deployment-NEUTRAL vite build whose
    # index.html references `./assets/`. Only a packaged release ships an index rebound to the
    # scoped path, so only a packaged release may retire the stable aliases — otherwise a bare
    # `online-serve` 404s every asset of a bare `npm run build`, which is exactly the source-tree
    # case these aliases exist for.
    packaged_release = bool(deployment_id) and not deployment_id.startswith("local-")

    @app.get("/runtime-config.json")
    async def runtime_config():
        doc = {"runtime": "online", "apiBase": "/api", "projectionBase": projection_base}
        if deployment_id:
            doc["deploymentId"] = deployment_id
        if media_base:
            doc["battleMediaBase"] = media_base
        return doc

    if replay_enabled:
        try:
            from .replay_routes import REPLAY_MAX_BODY, REPLAY_PREFIX, install_replay_routes
        except ModuleNotFoundError as exc:
            if exc.name and exc.name.startswith(("pcui.online.replay_routes", "pcui.replay")):
                raise RuntimeError(
                    "private replay modules are not included in this public build "
                    "(disable enable_replay / PCUI_ENABLE_REPLAY_API)"
                ) from None
            raise

        replay_prefix = REPLAY_PREFIX
        replay_max_body = REPLAY_MAX_BODY
        replay_handles = install_replay_routes(
            app,
            enforce_limits=True,
            llm_pool=llm_pool,
            provider=thinking_provider or provider,
            limits=limits,
            access_log=access_log,
            dev_key=dev_key,
            smoke_key=smoke_key,
            unmetered=unmetered,
            ndjson_wrapper=_ndjson_stream,
            wants_ndjson=_wants_ndjson,
        )

    if client_users is not None:
        from .client_users import ClientAuthError

        def _client_ip_bucket(request: Request) -> str:
            client_ip = request.client.host if request.client else "unknown"
            return limits.ip_hash(client_ip)[:16]

        async def _json_obj(request: Request) -> dict:
            try:
                body = await request.json()
            except Exception:
                raise HTTPException(400, _err("bad_input", "invalid JSON body")) from None
            if not isinstance(body, dict):
                raise HTTPException(400, _err("bad_input", "JSON object required"))
            return body

        def _session_payload(res, *, include_refresh: bool) -> dict:
            doc = {
                "ok": True,
                "userId": res.user_id,
                "username": res.username,
                "sessionId": res.session_id,
                "deviceTag": res.device_tag,
                "status": res.status,
                "features": res.features,
                "issuedAt": res.issued_at,
                "expiresAt": res.expires_at,
                "refreshAfter": res.refresh_after,
                "minBuildSeq": res.min_build_seq,
                "lease": res.lease,
            }
            if include_refresh and res.refresh_token:
                doc["refreshToken"] = res.refresh_token
            return doc

        def _auth_err(exc: ClientAuthError) -> HTTPException:
            detail = _err(exc.code, str(exc))
            if exc.extra:
                detail["error"].update(exc.extra)
            return HTTPException(exc.status, detail)

        @app.get("/api/client-auth/v1/pubkey")
        async def client_auth_pubkey(response: Response):
            response.headers["Cache-Control"] = "no-store"
            return {"algorithm": "Ed25519", "pubkey": client_users.pubkey_b64}

        @app.post("/api/client-auth/v1/challenge")
        async def client_auth_challenge(request: Request, response: Response):
            response.headers["Cache-Control"] = "no-store"
            body = await _json_obj(request)
            try:
                return await _in(client_pool, client_users.issue_challenge,
                    purpose=str(body.get("purpose") or "register"),
                    ip_bucket=_client_ip_bucket(request),
                )
            except ClientAuthError as exc:
                raise _auth_err(exc) from None

        @app.post("/api/client-auth/v1/register")
        async def client_auth_register(request: Request, response: Response):
            response.headers["Cache-Control"] = "no-store"
            body = await _json_obj(request)
            try:
                res = await _in(client_pool, client_users.register,
                    username=str(body.get("username") or ""),
                    password=str(body.get("password") or ""),
                    device_id=str(body.get("deviceId") or ""),
                    challenge=str(body.get("challenge") or ""),
                    nonce=str(body.get("nonce") or ""),
                    app=str(body.get("app") or "desktop"),
                    app_version=str(body.get("appVersion") or ""),
                    shell_version=str(body.get("shellVersion") or ""),
                    build_seq=int(body.get("buildSeq") or 0),
                    runtime_abi=str(body.get("runtimeAbi") or ""),
                    os_family=str(body.get("osFamily") or ""),
                    install_mode=str(body.get("installMode") or ""),
                    runtime_health=body.get("runtimeHealth"),
                    ip_bucket=_client_ip_bucket(request),
                )
            except (ValueError, TypeError):
                raise HTTPException(400, _err("bad_input", "invalid parameter")) from None
            except ClientAuthError as exc:
                raise _auth_err(exc) from None
            return _session_payload(res, include_refresh=True)

        @app.post("/api/client-auth/v1/login")
        async def client_auth_login(request: Request, response: Response):
            response.headers["Cache-Control"] = "no-store"
            body = await _json_obj(request)
            try:
                res = await _in(client_pool, client_users.login,
                    username=str(body.get("username") or ""),
                    password=str(body.get("password") or ""),
                    device_id=str(body.get("deviceId") or ""),
                    challenge=str(body.get("challenge") or ""),
                    nonce=str(body.get("nonce") or ""),
                    app=str(body.get("app") or "desktop"),
                    app_version=str(body.get("appVersion") or ""),
                    shell_version=str(body.get("shellVersion") or ""),
                    build_seq=int(body.get("buildSeq") or 0),
                    runtime_abi=str(body.get("runtimeAbi") or ""),
                    os_family=str(body.get("osFamily") or ""),
                    install_mode=str(body.get("installMode") or ""),
                    runtime_health=body.get("runtimeHealth"),
                    ip_bucket=_client_ip_bucket(request),
                )
            except (ValueError, TypeError):
                raise HTTPException(400, _err("bad_input", "invalid parameter")) from None
            except ClientAuthError as exc:
                raise _auth_err(exc) from None
            return _session_payload(res, include_refresh=True)

        @app.post("/api/client-auth/v1/heartbeat")
        async def client_auth_heartbeat(request: Request, response: Response):
            response.headers["Cache-Control"] = "no-store"
            body = await _json_obj(request)
            try:
                res = await _in(client_pool, client_users.heartbeat,
                    refresh_token=str(body.get("refreshToken") or ""),
                    device_id=str(body.get("deviceId") or ""),
                    app=str(body.get("app") or "desktop"),
                    app_version=str(body.get("appVersion") or ""),
                    shell_version=str(body.get("shellVersion") or ""),
                    build_seq=int(body.get("buildSeq") or 0),
                    runtime_abi=str(body.get("runtimeAbi") or ""),
                    os_family=str(body.get("osFamily") or ""),
                    install_mode=str(body.get("installMode") or ""),
                    runtime_health=body.get("runtimeHealth"),
                    telemetry=body.get("telemetry"),
                    ip_bucket=_client_ip_bucket(request),
                )
            except (ValueError, TypeError):
                raise HTTPException(400, _err("bad_input", "invalid parameter")) from None
            except ClientAuthError as exc:
                raise _auth_err(exc) from None
            return _session_payload(res, include_refresh=False)

        @app.post("/api/client-auth/v1/logout")
        async def client_auth_logout(request: Request, response: Response):
            response.headers["Cache-Control"] = "no-store"
            body = await _json_obj(request)
            await _in(client_pool, client_users.logout, refresh_token=str(body.get("refreshToken") or ""))
            return {"ok": True}

        def _admin_headers(response: Response) -> None:
            response.headers["Cache-Control"] = "no-store"
            response.headers["Vary"] = "X-PCUI-Dev-Key"

        def _validate_user_id(user_id: str) -> str:
            clean = (user_id or "").strip().lower()
            if not re.fullmatch(r"[0-9a-f]{16}", clean):
                raise HTTPException(400, _err("bad_input", "invalid client user id"))
            return clean

        def _validate_device_tag(dev_tag: str) -> str:
            clean = (dev_tag or "").strip().lower()
            if not re.fullmatch(r"[0-9a-f]{8,24}", clean):
                raise HTTPException(400, _err("bad_input", "invalid device tag"))
            return clean

        @app.get("/api/client-admin/v1/overview")
        async def client_admin_overview(request: Request, response: Response, eventsLimit: int = 60):
            _admin_headers(response)
            _require_owner_dev_key(request)
            return await _in(client_pool, client_users.overview, events_limit=max(1, min(200, int(eventsLimit))))

        @app.get("/api/client-admin/v1/users/{user_id}")
        async def client_admin_user_detail(user_id: str, request: Request, response: Response, days: int = 14):
            _admin_headers(response)
            _require_owner_dev_key(request)
            uid = _validate_user_id(user_id)
            try:
                return await _in(client_pool, client_users.user_detail, uid, days=days)
            except KeyError:
                raise HTTPException(404, _err("not_found", f"unknown client user: {uid}")) from None

        @app.post("/api/client-admin/v1/users/{user_id}/action")
        async def client_admin_user_action(user_id: str, request: Request, response: Response):
            _admin_headers(response)
            _require_owner_dev_key(request)
            uid = _validate_user_id(user_id)
            body = await _json_obj(request)
            act = str(body.get("action") or "").strip()
            try:
                if act == "ban":
                    res = await _in(client_pool, client_users.ban_user,
                        uid,
                        reason=str(body.get("reason") or ""),
                        ban_devices=bool(body.get("banDevices", False)),
                    )
                    return {**res, "action": act}
                if act == "unban":
                    res = await _in(client_pool, client_users.unban_user, uid, unban_devices=bool(body.get("unbanDevices", False)))
                    return {**res, "action": act}
                if act == "set_features":
                    feats = await _in(client_pool, client_users.set_user_features,
                        uid,
                        basic=None if "basic" not in body else bool(body["basic"]),
                        replay=None if "replay" not in body else bool(body["replay"]),
                        showdown=None if "showdown" not in body else bool(body["showdown"]),
                    )
                    return {"ok": True, "userId": uid, "action": act, "features": feats}
                if act == "revoke_sessions":
                    n = await _in(client_pool, client_users.revoke_user_sessions, uid)
                    return {"ok": True, "userId": uid, "action": act, "revokedSessions": n}
                if act == "set_note":
                    await _in(client_pool, client_users.set_user_note, uid, str(body.get("note") or ""))
                    return {"ok": True, "userId": uid, "action": act}
                raise ValueError(f"unsupported action: {act!r}")
            except KeyError:
                raise HTTPException(404, _err("not_found", f"unknown client user: {uid}")) from None
            except ValueError as exc:
                raise HTTPException(400, _err("bad_input", str(exc))) from None

        @app.post("/api/client-admin/v1/devices/{dev_tag}/action")
        async def client_admin_device_action(dev_tag: str, request: Request, response: Response):
            _admin_headers(response)
            _require_owner_dev_key(request)
            tag = _validate_device_tag(dev_tag)
            body = await _json_obj(request)
            act = str(body.get("action") or "").strip()
            try:
                if act == "ban":
                    await _in(client_pool, client_users.set_device_ban, tag, banned=True, reason=str(body.get("reason") or ""))
                    return {"ok": True, "deviceTag": tag, "action": act}
                if act == "unban":
                    await _in(client_pool, client_users.set_device_ban, tag, banned=False)
                    return {"ok": True, "deviceTag": tag, "action": act}
                raise ValueError(f"unsupported action: {act!r}")
            except KeyError:
                raise HTTPException(404, _err("not_found", f"unknown device: {tag}")) from None
            except ValueError as exc:
                raise HTTPException(400, _err("bad_input", str(exc))) from None

        @app.post("/api/client-admin/v1/policy")
        async def client_admin_policy(request: Request, response: Response):
            _admin_headers(response)
            _require_owner_dev_key(request)
            body = await _json_obj(request)
            try:
                pol = await _in(client_pool, client_users.set_policy,
                    registration_enabled=None if "registrationEnabled" not in body else bool(body["registrationEnabled"]),
                    default_features=body.get("defaultFeatures") if isinstance(body.get("defaultFeatures"), dict) else None,
                    min_build_seq=None if "minBuildSeq" not in body else int(body["minBuildSeq"]),
                )
            except (ValueError, TypeError) as exc:
                raise HTTPException(400, _err("bad_input", str(exc))) from None
            return {"ok": True, "policy": pol}

    if desktop_updates is not None:
        @app.post("/api/client-update/v1/check")
        async def client_update_check(request: Request, response: Response):
            response.headers["Cache-Control"] = "no-store"
            try:
                body = await request.json()
            except Exception:
                raise HTTPException(400, _err("bad_input", "invalid JSON body")) from None
            if not isinstance(body, dict):
                raise HTTPException(400, _err("bad_input", "JSON object required"))
            min_override = 0
            if client_users is not None:
                min_override = int((await _in(client_pool, client_users.get_policy)).get("minBuildSeq") or 0)
            try:
                build_seq = int(body.get("buildSeq") or 0)
            except (TypeError, ValueError):
                build_seq = 0
            raw_dp_compat = body.get("dataPackCompatMax")
            dp_compat_max = raw_dp_compat if type(raw_dp_compat) is int and raw_dp_compat >= 0 else None
            return await _in(client_pool, desktop_updates.evaluate,
                platform_id=str(body.get("platform") or "win64"),
                build_seq=build_seq,
                shell_version=str(body.get("shellVersion") or "0.0.0"),
                runtime_abi=str(body.get("runtimeAbi") or ""),
                active_layers=body.get("layers") if isinstance(body.get("layers"), dict) else None,
                channel=str(body.get("channel") or "stable"),
                min_required_override=min_override,
                data_pack_compat_max=dp_compat_max,
            )

    if packaged_release:
        async def removed_stable_static():
            raise HTTPException(
                404,
                _err("not_found", "stable release asset aliases are disabled"),
                headers={"Cache-Control": "no-store"},
            )

        for route in ("/projection", "/projection/{path:path}", "/assets", "/assets/{path:path}"):
            app.add_api_route(
                route,
                removed_stable_static,
                methods=["GET", "HEAD"],
                include_in_schema=False,
            )
    if projection_dir is not None and projection_dir.is_dir():
        app.mount(
            projection_base,
            StaticFiles(directory=str(projection_dir)),
            name="projection",
        )
    if release_prefix and dist_dir is not None and (dist_dir / "assets").is_dir():
        app.mount(
            f"{release_prefix}/dist/assets",
            StaticFiles(directory=str(dist_dir / "assets")),
            name="release-assets",
        )
    async def unmatched_online_api():
        raise HTTPException(
            404,
            _err("not_found", "unknown API endpoint"),
            headers={"Cache-Control": "no-store"},
        )

    app.add_api_route(
        "/api/{unmatched_api_path:path}",
        unmatched_online_api,
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        include_in_schema=False,
    )

    if dist_dir is not None and dist_dir.is_dir():
        from ..server import _SpaStaticFiles
        app.mount("/", _SpaStaticFiles(directory=str(dist_dir), html=True), name="spa")

    # Online worker strategy (§8): UNLIKE the resident local pool, reclaim idle query workers so
    # the QA box does not hold dex/meta subprocesses against Nextcloud's memory. A lightweight
    # background tick reaps workers idle past the threshold; the next request lazily respawns.
    if idle_reap_seconds and hasattr(pool, "reap_idle"):
        reaper: dict[str, asyncio.Task] = {}

        @app.on_event("startup")
        async def _start_reaper() -> None:
            cadence = min(60.0, float(idle_reap_seconds))

            async def loop() -> None:
                try:
                    while True:
                        await asyncio.sleep(cadence)
                        await asyncio.to_thread(pool.reap_idle, idle_reap_seconds)
                except asyncio.CancelledError:
                    pass
            reaper["task"] = asyncio.create_task(loop())

        @app.on_event("shutdown")
        async def _stop_reaper() -> None:
            t = reaper.get("task")
            if t is not None:
                t.cancel()
            if hasattr(pool, "shutdown"):
                await asyncio.to_thread(pool.shutdown)

    return app
