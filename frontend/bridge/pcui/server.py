"""FastAPI app for `pcui serve` (frontend/design.md §4): DTO-mapped query endpoints over the
worker pool, the session/artifact store with optimistic locking + SSE, and the bootstrap
security gate. Every skill call is a whitelisted command with controlled argument
construction — no argv/path passthrough from the client, ever."""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import threading
import time
import hashlib
import math
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.datastructures import Headers
from starlette.middleware.gzip import GZipMiddleware, GZipResponder, IdentityResponder
from starlette.staticfiles import StaticFiles

from . import mappers
from .capabilities import assemble
from .local_reuse import (
    LOCAL_CLI_OP_MAX_BYTES,
    LocalReuseError,
    dex_data_digest,
    validate_cli_op_request,
    validate_cli_session_request,
    verify_server_identity,
)
from .paths import META_DATA, SKILLS_ROOT
from .security import COOKIE_NAME, Security
from .session_gates import gate_artifacts
from .store import Conflict, NotFound, Store
from .team_diagnose import validate_team
from .team_matchup import MatchupInputError, run_actual_matchup
from .team_tune import TuneInputError, run_team_tune, run_team_tune_frontier
from .worker import WorkerError, WorkerPool, WorkerTimeoutError

MAX_BODY = 2 * 1024 * 1024
LOCAL_REPLAY_SESSION_IDLE_TTL_SECONDS = 7 * 24 * 3600
QUERY_TIMEOUT = 60.0
TEAM_TIMEOUT = 600.0
SSE_PING_SECONDS = 15.0
SSE_RETRY_MS = 3000
# One wait poll stays well under the CDN-free loopback's limits and the CLI's own read timeout; the
# CLI polls again at once, so a waiter counts as present for a poll plus this grace.
WAIT_POLL_SECONDS = 25.0
WAIT_GRACE_SECONDS = 15.0
# A failed operator run stays on the session for this long, so the reader sees what went wrong.
FAILED_RUN_SECONDS = 600.0
PANEL_KINDS = ("decision", "intake-answer")


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")
_DEPLOYMENT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{2,80}\Z")

# The startup prewarm's GIL-heavy stage waits this long without a new request (the first page has
# finished loading), but never longer than the cap.
PREWARM_QUIET_S = 1.0
PREWARM_QUIET_MAX_S = 15.0


class _RequestClock:
    """Notes when the latest HTTP request arrived. Pure ASGI, so streamed bodies (NDJSON, SSE)
    pass through untouched; installed only when the bridge prewarms."""

    def __init__(self, app: Any, clock: dict[str, float]) -> None:
        self.app, self.clock = app, clock

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            self.clock["last"] = time.monotonic()
        await self.app(scope, receive, send)


# Never GZip streaming endpoints (Starlette's GZipResponder buffers zlib blocks without flushing
# while `more_body=True`, stalling live MJPEG / NDJSON feeds for seconds or indefinitely) or
# already-compressed media payloads (JPEG/PNG/MP4/WebM/audio).
_GZIP_EXCLUDED_CONTENT_TYPES = (
    "text/event-stream",
    "multipart/x-mixed-replace",
    "application/x-ndjson",
    "image/",
    "video/",
    "audio/",
)


class _SelectiveIdentityResponder(IdentityResponder):
    async def send_with_compression(self, message: Any) -> None:
        if message["type"] == "http.response.start":
            await super().send_with_compression(message)
            headers = Headers(raw=self.initial_message["headers"])
            if headers.get("content-type", "").strip().lower().startswith(_GZIP_EXCLUDED_CONTENT_TYPES):
                self.content_type_is_excluded = True
            return
        await super().send_with_compression(message)


class _SelectiveGZipResponder(GZipResponder):
    async def send_with_compression(self, message: Any) -> None:
        if message["type"] == "http.response.start":
            await super().send_with_compression(message)
            headers = Headers(raw=self.initial_message["headers"])
            if headers.get("content-type", "").strip().lower().startswith(_GZIP_EXCLUDED_CONTENT_TYPES):
                self.content_type_is_excluded = True
            return
        await super().send_with_compression(message)


class _SelectiveGZipMiddleware(GZipMiddleware):
    """GZipMiddleware that passes live streams and already-compressed media through unbuffered."""

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":  # pragma: no cover
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        if "gzip" in headers.get("Accept-Encoding", ""):
            responder: Any = _SelectiveGZipResponder(self.app, self.minimum_size, compresslevel=self.compresslevel)
        else:
            responder = _SelectiveIdentityResponder(self.app, self.minimum_size)
        await responder(scope, receive, send)

DEX_KINDS = ("pokemon", "move", "item", "ability", "nature")
DEX_MAPPERS = {"pokemon": mappers.map_pokemon, "move": mappers.map_move,
               "item": mappers.map_item, "ability": mappers.map_ability,
               "nature": mappers.map_nature}
# team ops the bridge accepts inside a session spec (deterministic operators only).
TEAM_OPS = {"parse", "validate", "diagnose", "matchup", "select", "repset", "observed",
            "landscape", "search", "show", "oppmatrix", "topmeta", "frame",
            "slate-evaluate", "fill", "tune", "replace", "vocab", "schema", "review", "try",
            "type-matchup", "rules-facts", "speed-ladder", "counters", "ko-scan", "scenario",
            "threshold", "code", "team-code", "code-status", "image-ocr", "field-buckets"}
# Session-op fields team.py treats as LOCAL FILE PATHS. The bridge never forwards client
# strings here (arbitrary-file read, §4.3); clients send inline JSON and the bridge
# materializes it into controlled temp files.
TEAM_FILE_FIELDS = ("file", "context", "frame_output", "seen_teams", "set",
                    "conditions", "changes", "focus", "opponents", "field_pool")


def _raw_or_error(doc: Any) -> Any:
    """Pass a CLI error shape through as a 404/400 instead of mapping it."""
    if isinstance(doc, dict) and doc.get("error"):
        code = doc["error"].get("code", "bad_input")
        raise HTTPException(404 if code == "not_found" else 400, detail=doc)
    return doc


# The per-slot placeholder a batch endpoint puts where a non-object input was, so the input→result
# position contract holds. Matches the uniform ErrorShape (ok:false + error) the batch DTOs validate
# against (read-only; safe to share one instance across slots).
_BAD_INPUT_ITEM = {"ok": False, "error": {"code": "bad_input", "message": "item must be an object"}}


_RELATIVE_REF_RE = re.compile(r"""((?:src|href)=["'])\./""")


class _SpaStaticFiles(StaticFiles):
    """Static SPA hosting: unknown paths fall back to index.html so client-side routes
    survive a refresh (the /api and /projection mounts resolve first). Starlette signals
    a missing file either as a 404 response or an HTTPException depending on version —
    handle both."""

    async def get_response(self, path: str, scope):  # type: ignore[override]
        from starlette.exceptions import HTTPException as StarletteHTTPException
        # A stale tab may request a chunk from the previous Vite build. Returning index.html
        # with 200 for /assets/*.js turns that into a misleading module/MIME error; keep the
        # real 404 so the client can offer a reload while SPA routes still fall back below.
        asset_path = path.lstrip("./\\")
        if asset_path == "assets" or asset_path.startswith(("assets/", "assets\\")):
            return await super().get_response(path, scope)
        if asset_path == "favicon.ico":
            response = await super().get_response(path, scope)
            response.headers["Cache-Control"] = "no-store"
            return response
        served_index = False
        try:
            response = await super().get_response(path, scope)
            if response.status_code == 404:
                response = await super().get_response("index.html", scope)
                served_index = True
        except StarletteHTTPException as e:
            if e.status_code != 404:
                raise
            response = await super().get_response("index.html", scope)
            served_index = True
        # The SPA entry must revalidate on every load: it names the current hashed JS/CSS bundles, so
        # a heuristically cached index.html leaves a new deploy invisible until a hard refresh (same
        # class of bug as the client-side manifest no-store fix). The bundles themselves are content-
        # hashed and stay immutable-cacheable.
        # "." is what Starlette's normpath yields for a bare "/" request; "" / "index.html" cover the
        # other direct hits, and served_index covers client-route fallbacks.
        if served_index and response.status_code == 200:
            # A deploy-neutral build names its bundles `./assets/...`. Served as the fallback for a
            # nested client route (`/meta/<slug>`), that resolves under the route (`/meta/assets/`)
            # and every bundle comes back as this same HTML. The SPA is always mounted at the root,
            # so root the relative references; a release-bound index uses absolute scoped URLs and
            # passes through unchanged.
            index = Path(self.directory or ".") / "index.html"
            html = _RELATIVE_REF_RE.sub(r"\1/", index.read_text(encoding="utf-8"))
            response = Response(html, media_type="text/html")
        if served_index or path in ("", ".", "index.html"):
            response.headers["Cache-Control"] = "no-cache"
        return response


def battle_media_pack_sprites(pack_dir: Path) -> tuple[bool, bool]:
    """Return `(has_champions_3d, has_classic_pixel)` for a local `battle-media-pack`.

    Manifest flags win; a missing/unreadable manifest or a false flag falls back to the sprite
    directory actually shipped (`sprites/champions-static`, `sprites/gen5`). Shared by `pcui serve`
    and the desktop sidecar so both gate `/battle-media` identically."""
    doc: dict[str, Any] = {}
    mpath = pack_dir / "manifest.json"
    if mpath.is_file():
        try:
            loaded = json.loads(mpath.read_text(encoding="utf-8"))
            doc = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            doc = {}
    has_3d = bool(doc.get("hasChampions3d")) or (pack_dir / "sprites" / "champions-static").is_dir()
    has_pixel = bool(doc.get("hasClassicPixel")) or (pack_dir / "sprites" / "gen5").is_dir()
    return has_3d, has_pixel


def _battle_media_has_sprites(pack_dir: Path) -> bool:
    """Return True when a local `battle-media-pack` ships uniform 3D or crisp pixel front/back sprites."""
    return any(battle_media_pack_sprites(pack_dir))


def create_app(store: Store, pool: WorkerPool, security: Security,
               deployment_id: str | None = None,
               dist_dir: Path | None = None,
               projection_dir: Path | None = None,
               bind_host: str = "127.0.0.1", workspace=None,
               enable_replay: bool | None = None,
               enable_battle: bool | None = None,
               capabilities_filter: Any = None,
               battle_media_base: str | None = None,
               battle_media_dir: Path | None = None,
               runtime_extra: dict[str, Any] | None = None,
               prewarm: bool = False) -> FastAPI:
    replay_enabled = (
        os.environ.get("PCUI_ENABLE_REPLAY_API") == "1"
        if enable_replay is None else bool(enable_replay)
    )
    battle_enabled = (
        os.environ.get("PCUI_ENABLE_BATTLE_API") == "1"
        if enable_battle is None else bool(enable_battle)
    )
    media_base = (
        (battle_media_base if battle_media_base is not None else os.environ.get("PCUI_BATTLE_MEDIA_BASE", ""))
        .strip() or None
    )
    if media_base is None and battle_media_dir is not None and battle_media_dir.is_dir() and _battle_media_has_sprites(battle_media_dir):
        media_base = "/battle-media"
    if deployment_id is not None and not _DEPLOYMENT_ID_RE.fullmatch(deployment_id):
        raise ValueError(f"invalid deployment id: {deployment_id!r}")
    app = FastAPI(title="pcui bridge", docs_url=None, redoc_url=None, openapi_url=None)
    # The projection's matchup grids are large, highly repetitive JSON (the variant-expanded doubles
    # KO grid is ~13 MB raw) and compress to 6-8% of that. Serving them uncompressed would send
    # ~13 MB where ~0.8 MB suffices, so compression is not an optimisation here — it is what makes
    # shipping the full grid viable at all.
    app.add_middleware(_SelectiveGZipMiddleware, minimum_size=1024)
    state: dict[str, Any] = {"capabilities": None}
    caps_lock = asyncio.Lock()               # assemble the ~40MB digest at most once, even
    #                                          under concurrent first requests
    trend_cache: dict[str, tuple[float, Any]] = {}   # format -> (mtime, mapped TrendDto)
    # format -> (mtime, compact raw store, mapped per-Pokemon DTOs)
    usage_trend_cache: dict[str, tuple[float, dict, dict[str, Any]]] = {}
    ko_trend_cache: dict[str, tuple[float, dict, dict[str, Any]]] = {}
    oppcache_cache: dict[str, tuple[float, Any]] = {}   # "format:view" -> (mtime, mapped DTO)
    learners_cache: dict[str, Any] = {"doc": None}      # read-only dex data: build once per process
    # format -> ((ko_mtime, rk_mtime), raw KO doc, row-by-slug, mapped DTOs, ko_index, usage_ranks)
    ko_cache: dict[str, tuple[tuple[float, float], dict, dict, dict[str, Any], dict | None, dict[str, int]]] = {}
    # format -> (input mtimes, {docs, mapped rankings by scope, mapped details by slug})
    top_meta_cache: dict[str, tuple[tuple, dict[str, Any]]] = {}
    # format -> ((details mtime, ko mtime), facets DTO)
    facets_cache: dict[str, tuple[tuple[float, float], Any]] = {}
    # (season, format) -> {English canonical: usage rank}; the KO panels pair each opponent with
    # how often it is actually played, which is what lets a reader discount pure exposure.
    usage_rank_cache: dict[tuple[str, str], tuple[float, dict[str, int]]] = {}
    subscribers: set[asyncio.Queue] = set()
    loop_ref: dict[str, asyncio.AbstractEventLoop] = {}
    # When the operator deliberately binds beyond localhost (cli.py prints a warning and
    # requires typed consent), the localhost host/origin allowlist would otherwise reject
    # every real request — so relax it for the consented bind and rely on the CLI-secret /
    # cookie auth. A localhost bind keeps the strict anti-DNS-rebinding gate.
    allow_any_host = not security.host_allowed(bind_host)

    async def query(cli_id: str, argv: list[str], stdin: str | None = None,
                    timeout: float = QUERY_TIMEOUT) -> Any:
        """Run a worker query and parse it, mapping failures to structured error responses
        instead of a bare 500: a worker timeout -> 504, unparseable CLI output -> 502."""
        try:
            return await asyncio.to_thread(pool.request_json, cli_id, argv, stdin, timeout)
        except WorkerError as e:
            raise HTTPException(504, {"error": {"code": "bad_input", "message": str(e)}})
        except (json.JSONDecodeError, ValueError):
            raise HTTPException(502, {"error": {"code": "bad_input",
                                     "message": f"{cli_id} produced no parseable output"}})

    def publish(name: str | None, payload: dict) -> None:
        """Queue one SSE message for every open stream; unnamed messages are artifact appends."""
        loop = loop_ref.get("loop")
        if loop is None:
            return
        for q in list(subscribers):
            loop.call_soon_threadsafe(q.put_nowait, (name, payload))

    # What the daemon itself sees happening in a session, never stored: an operator it is running
    # for the assistant (`pcui run --session`), and an assistant blocked in `pcui session wait`.
    # Both are live observations, so they may say "running" or "waiting" where the ledger cannot.
    activity: dict[str, dict] = {}
    waiters: dict[str, dict] = {}
    picked: dict[str, int] = {}         # session -> newest panel answer sequence a wait handed over
    wakers: dict[str, set[asyncio.Event]] = {}
    active_runs: set[object] = set()

    def on_event(event: dict) -> None:
        publish(None, event)
        loop = loop_ref.get("loop")
        for waker in list(wakers.get(event["sessionId"], ())):
            if loop is not None:
                loop.call_soon_threadsafe(waker.set)

    store.subscribe(on_event)

    def live_view(view: dict) -> dict:
        now = time.time()
        run = activity.get(view["id"])
        if run and run["state"] == "failed" and now - run["ended"] > FAILED_RUN_SECONDS:
            activity.pop(view["id"], None)
            run = None
        if run:
            view["activity"] = {key: value for key, value in run.items() if key not in ("started", "ended")}
        wait = waiters.get(view["id"])
        if wait and wait["until"] > now:
            view["waiting"] = {"kinds": wait["kinds"], "until": _iso(wait["until"])}
        if view["id"] in picked:
            view["pickedUp"] = picked[view["id"]]
        return view

    # Local battle log (`battles.db` in the workspace); opened below only when the replay workbench is on.
    battle_log_box: dict[str, Any] = {"log": None}

    def _open_battle_log(ws) -> None:
        from .battle_log import BattleLog
        old = battle_log_box["log"]
        battle_log_box["log"] = BattleLog(ws.path / "battles.db") if ws is not None else None
        if old is not None:
            old.close()

    def close_workspace():
        if workspace is not None:
            if battle_log_box["log"] is not None:
                battle_log_box["log"].close()
                battle_log_box["log"] = None
            store.close()
            workspace.close()
    app.state.close_workspace = close_workspace

    def workspace_call(action):
        from .workspace import WorkspaceError
        if workspace is None:
            raise HTTPException(503, "workspace not configured")
        try:
            return action()
        except WorkspaceError as exc:
            raise HTTPException(exc.status, {"error": {"code": exc.code, "message": exc.code}}) from exc
        except OSError as exc:
            raise HTTPException(422, {"error": {"code": "workspace_io_error", "message": "Workspace I/O failed"}}) from exc

    @app.get("/api/workspace")
    async def workspace_info():
        return workspace_call(lambda: workspace.info())

    @app.post("/api/workspace/pick-folder")
    async def pick_workspace_folder(body: dict):
        from .folder_picker import choose_folder
        from .workspace import WorkspaceError
        def validate():
            workspace.check(body.get("workspaceId"))
            if not isinstance(body.get("lang"), str) or body["lang"] not in {"zh", "en", "ja"}:
                raise WorkspaceError("bad_input", 400)
            return workspace.project
        initial = workspace_call(validate)
        # The helper owns its GUI thread; it never receives or touches a Store connection.
        try:
            selected = await asyncio.to_thread(choose_folder, initial, body["lang"])
        except WorkspaceError as exc:
            raise HTTPException(exc.status, {"error": {"code": exc.code, "message": exc.code}}) from exc
        workspace_call(lambda: workspace.check(body.get("workspaceId")))
        return {"path": selected}

    @app.post("/api/workspace/switch")
    async def switch_workspace(body: dict):
        nonlocal workspace, store
        def switch():
            workspace.check(body.get("workspaceId"))
            mgr = local_stream_handles["manager_box"]["mgr"] if local_stream_handles else None
            if active_runs or (mgr is not None and mgr.busy):
                from .workspace import WorkspaceError
                raise WorkspaceError("workspace_busy")
            if not isinstance(body.get("path"), str) or not isinstance(body.get("migrate"), bool):
                from .workspace import WorkspaceError
                raise WorkspaceError("bad_input", 400)
            return workspace.switch(body["path"], body["migrate"], store)
        next_workspace, next_store = workspace_call(switch)
        if next_workspace is not workspace:
            old_workspace, old_store = workspace, store
            workspace, store = next_workspace, next_store
            store.subscribe(on_event)
            if battle_log_box["log"] is not None:
                _open_battle_log(workspace)
            old_store.close(); old_workspace.close()
            activity.clear(); waiters.clear(); picked.clear(); diagnosis_reports.clear()
            for events in wakers.values():
                for event in events:
                    event.set()
        return workspace.info()

    @app.get("/api/workspace/library")
    async def workspace_library():
        return workspace_call(lambda: workspace.library())

    @app.post("/api/workspace/import-browser")
    async def import_browser_library(body: dict):
        workspace_call(lambda: workspace.import_browser(body))
        return {"ok": True}

    @app.post("/api/workspace/library")
    async def save_workspace_library(body: dict):
        return workspace_call(lambda: workspace.put_library(body))

    @app.get("/api/workspace/records")
    async def workspace_records():
        return workspace_call(lambda: {"workspaceId": workspace.identity, "records": workspace.records()})

    @app.post("/api/workspace/records")
    async def save_workspace_record(body: dict):
        if not isinstance(body.get("record"), dict):
            raise HTTPException(400, "record required")
        workspace_call(lambda: workspace.edit_records(body.get("workspaceId"), record=body["record"]))
        return {"ok": True}

    @app.post("/api/workspace/records/delete")
    async def delete_workspace_records(body: dict):
        if not isinstance(body.get("ids"), list) or any(not isinstance(value, str) for value in body["ids"]):
            raise HTTPException(400, "ids required")
        workspace_call(lambda: workspace.edit_records(body.get("workspaceId"), ids=body["ids"]))
        return {"ok": True}

    @app.middleware("http")
    async def gate(request: Request, call_next):
        if not allow_any_host:
            host_hdr = request.headers.get("host")
            if not security.host_allowed(host_hdr):
                return Response(status_code=403, content="forbidden host")
            if not security.origin_allowed(request.headers.get("origin"), host_hdr):
                return Response(status_code=403, content="forbidden origin")
            if not security.fetch_site_allowed(request.headers.get("sec-fetch-site")):
                return Response(status_code=403, content="forbidden fetch site")
            if request.url.path.startswith("/api/") and request.method in ("POST", "PUT", "PATCH"):
                ct = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                if ct in ("application/x-www-form-urlencoded", "multipart/form-data", "text/plain"):
                    return Response(status_code=403, content="forbidden simple-request content-type")
        # Body-size gate. Parse Content-Length defensively (a bogus value must be a 400, not a
        # 500), and require it on body-bearing methods: a chunked request carries no
        # Content-Length and would otherwise bypass MAX_BODY entirely with unbounded buffering.
        cl = request.headers.get("content-length")
        try:
            length = int(cl) if cl is not None else None
        except ValueError:
            return Response(status_code=400, content="invalid content-length")
        large_workspace_body = (
            request.url.path.startswith("/api/workspace/records")
            or request.url.path == "/api/workspace/library"
            or request.url.path == "/api/workspace/import-browser"
        )
        if large_workspace_body:
            body_limit = 32 * 1024 * 1024
        elif request.url.path in ("/api/team/ocr", "/api/local/replay-stream/v1/diagnose-frame"):
            body_limit = 6 * 1024 * 1024
        elif request.url.path == "/api/local/cli-op":
            body_limit = LOCAL_CLI_OP_MAX_BYTES
        else:
            body_limit = MAX_BODY
        if length is not None and length > body_limit:
            # Drain a BOUNDED oversize before answering so the client's send() completes and can READ
            # this 413, instead of the Windows connection RST it sees when the socket closes with the
            # request body still unread. The pcui client also pre-checks size (cli.MAX_REQUEST_BODY);
            # this backstops other callers. Absurd bodies (> 4x the cap) are left to reset (rare).
            if length <= 4 * body_limit:
                await request.body()
            return Response(status_code=413, media_type="application/json",
                            content=json.dumps({"error": {"code": "body_too_large", "limit": body_limit}}),
                            headers={"Connection": "close"})
        if length is None and request.method in ("POST", "PUT", "PATCH"):
            return Response(status_code=411, content="length required")
        # On loopback (`not allow_any_host`), strict Host + Origin checks above block DNS rebinding
        # and cross-site browser CSRF directly without expiring bootstrap tokens; non-loopback
        # consented binds require X-PCUI-Secret or the session cookie.
        if request.url.path.startswith("/api/"):
            if allow_any_host and request.url.path != "/api/bootstrap":
                if not security.is_authenticated(request.cookies.get(COOKIE_NAME),
                                                 request.headers.get("x-pcui-secret")):
                    return Response(status_code=401, content="unauthenticated")
            expected_workspace = request.headers.get("x-pcui-workspace")
            if workspace is not None and expected_workspace and expected_workspace != workspace.identity:
                return JSONResponse(status_code=409, content={"detail": {"error": {"code": "workspace_changed", "message": "Workspace changed"}}})
        return await call_next(request)

    @app.get("/runtime-config.json")
    async def runtime_config():
        # Host-specific hints (the desktop client adds `shell`) never override the core keys.
        doc = {**(runtime_extra or {}), "runtime": "local", "apiBase": "/api", "projectionBase": "/projection"}
        if media_base:
            doc["battleMediaBase"] = media_base
            if "battleMedia3d" not in doc and battle_media_dir is not None and battle_media_dir.is_dir():
                doc["battleMedia3d"] = battle_media_pack_sprites(battle_media_dir)[0]
        return doc

    @app.get("/api/health")
    async def health():
        return {"ok": True}

    @app.post("/api/bootstrap")
    async def bootstrap():
        return {"ok": True}

    def _capabilities_data_generation() -> str:
        """Fast stat-only generation stamp over shipped skill data so in-place data refreshes
        invalidate cached capabilities instead of serving stale fingerprints."""
        parts: list[str] = []
        scan_dirs = (
            SKILLS_ROOT / "pokemon-champions-meta" / "data",
            SKILLS_ROOT / "pokemon-champions-dex" / "data",
            SKILLS_ROOT / "pokemon-champions-team" / "data" / "teams",
            SKILLS_ROOT / "pokemon-champions-team" / "data" / "opponent_cache",
            SKILLS_ROOT / "pokemon-champions-team" / "data" / "top_meta",
            SKILLS_ROOT / "ncp-damage-calculator" / "scripts",
            SKILLS_ROOT / "ncp-damage-calculator" / "scripts" / "script_res",
        )
        for directory in scan_dirs:
            if not directory.is_dir():
                continue
            try:
                for p in sorted(directory.iterdir(), key=lambda x: x.name):
                    if not p.is_file() or p.name.endswith(("-wal", "-shm", "-journal")):
                        continue
                    if p.suffix not in (".json", ".jsonl", ".sqlite", ".js"):
                        continue
                    st = p.stat()
                    parts.append(f"{p.relative_to(SKILLS_ROOT).as_posix()}:{st.st_mtime_ns}:{st.st_size}")
            except OSError:
                continue
        return "|".join(parts)

    async def assembled_capabilities() -> dict:
        async with caps_lock:                  # assembled once per data generation; the lock stops
            gen = _capabilities_data_generation()
            if state["capabilities"] is None or state.get("capabilities_gen") != gen:
                report: dict[str, Any] = {}
                caps = await asyncio.to_thread(
                    assemble, pool, deployment_id, None, report)
                if replay_enabled and "replay.workbench" not in caps.get("capabilities", []):
                    caps = {**caps, "capabilities": [*caps.get("capabilities", []), "replay.workbench"]}
                if battle_enabled and "battle.client" not in caps.get("capabilities", []):
                    caps = {**caps, "capabilities": [*caps.get("capabilities", []), "battle.client"]}
                if battle_log_box.get("mounted") and "battle.log" not in caps.get("capabilities", []):
                    caps = {**caps, "capabilities": [*caps.get("capabilities", []), "battle.log"]}
                state["capabilities"] = caps
                state["capabilities_gen"] = gen
                state["projection_stale"] = bool(report.get("projectionStale"))
        return state["capabilities"]

    @app.get("/api/capabilities")
    async def capabilities():
        base = await assembled_capabilities()
        if callable(capabilities_filter):
            return capabilities_filter({**base, "capabilities": list(base.get("capabilities", []))})
        return base

    if prewarm:
        # Do the first pages' expensive reads while the UI is still loading, the way a release does
        # them at build time (build_projection): the handshake, then the opponent-cache views.
        # Each stage's own lock makes a request that arrives early wait for this pass rather than
        # start a second one; a failure leaves that cache empty, so the request retries and reports.
        activity = {"last": time.monotonic()}
        app.add_middleware(_RequestClock, clock=activity)

        async def _prewarm() -> None:
            try:
                await assembled_capabilities()
            except Exception as exc:  # noqa: BLE001 - the first request retries it
                print(f"WARNING: capabilities prewarm failed: {exc!r}", file=sys.stderr, flush=True)
            # After the handshake on purpose: its source fingerprints leave the prior-rule
            # validation process-cached, which the opponent-cache load then reuses instead of
            # racing it. Parsing and mapping that cache holds the GIL for seconds, so it also waits
            # for the first page to stop requesting (it delayed the home page's first paint ~0.4 s);
            # a page that needs the cache sooner loads it itself under the same lock.
            deadline = time.monotonic() + PREWARM_QUIET_MAX_S
            while time.monotonic() < deadline and time.monotonic() - activity["last"] < PREWARM_QUIET_S:
                await asyncio.sleep(0.1)
            for fmt in ("single", "double"):     # single first, every page's default format
                try:
                    await asyncio.to_thread(oppcache_view, fmt, "sets")
                except Exception as exc:  # noqa: BLE001 - the first request retries it
                    print(f"WARNING: opponent cache prewarm ({fmt}) failed: {exc!r}",
                          file=sys.stderr, flush=True)

        @app.on_event("startup")
        async def _start_prewarm() -> None:
            state["prewarm"] = asyncio.create_task(_prewarm())

        @app.on_event("shutdown")
        async def _stop_prewarm() -> None:
            task = state.pop("prewarm", None)
            if task is not None and not task.done():
                task.cancel()

    @app.get("/api/console")
    async def console_status():
        """What the Console's setup card shows: whether an assistant can reach this bridge, and
        whether the static pages were built from the skill data being served."""
        from .agent_setup import companion_report, pcui_command
        await assembled_capabilities()
        return {"pcuiCommand": pcui_command(), "companion": companion_report(),
                "projectionStale": state.get("projection_stale", False)}

    # -- dex ---------------------------------------------------------------------------

    @app.post("/api/dex/{kind}")
    async def dex_query(kind: str, body: dict):
        if kind not in DEX_KINDS:
            raise HTTPException(404, "unknown dex kind")
        name = str(body.get("name", ""))[:200]
        if not name:
            raise HTTPException(400, "name required")
        if name.startswith("-"):
            # A leading '-' would be parsed as a CLI flag (argparse SystemExit, empty stdout)
            # rather than a query term; no dex name starts with one. Reject up front.
            raise HTTPException(400, "name must not start with '-'")
        doc = await query("dex", [kind, name, "--format", "json"])
        return DEX_MAPPERS[kind](_raw_or_error(doc))

    @app.get("/api/dex/learners")
    async def dex_learners():
        """Move -> learners index for the browse filter. Cached for the process: the dex database
        is read-only shipped data, so this cannot go stale under a running bridge."""
        def _build() -> Any:
            if learners_cache.get("doc") is None:
                learners_cache["doc"] = mappers.learners_index()
            return learners_cache["doc"]

        return await asyncio.to_thread(_build)

    @app.post("/api/dex/resolve/batch")
    async def dex_resolve(body: dict):
        names = [str(n)[:200] for n in (body.get("names") or [])][:100]
        if not names:
            raise HTTPException(400, "names required")
        if any(n.startswith("-") for n in names):
            raise HTTPException(400, "names must not start with '-'")
        argv = ["resolve", *names, "--format", "json"]
        kind = body.get("kind")
        if kind in DEX_KINDS:
            argv += ["--kind", kind]
        doc = await query("dex", argv)
        return [mappers.map_resolve_entry(e) for e in doc]

    # -- meta --------------------------------------------------------------------------

    def _usage_ranks(season: str, format: str) -> dict[str, int]:
        """English canonical -> this format's usage rank, cached on the ranking file's mtime."""
        path = META_DATA / f"ranking_{season}_{format}.json"
        if not path.exists():
            return {}
        mtime = path.stat().st_mtime
        cached = usage_rank_cache.get((season, format))
        if cached is None or cached[0] != mtime:
            rows = json.loads(path.read_text(encoding="utf-8")).get("rows") or []
            cached = (mtime, {r["pokemon_en"]: r["rank"] for r in rows if r.get("pokemon_en")})
            usage_rank_cache[(season, format)] = cached
        return cached[1]

    @app.get("/api/meta/ranking")
    async def meta_ranking(format: str = "single", limit: int = 50):
        if format not in ("single", "double"):
            raise HTTPException(400, "format must be single|double")
        limit = max(1, min(int(limit), 300))
        doc = await query("meta",
                          ["ranking", "--format", format, "--limit", str(limit),
                           "--output", "json"])
        return mappers.map_ranking(_raw_or_error(doc))

    @app.get("/api/meta/detail")
    async def meta_detail(format: str, pokemon: str):
        if format not in ("single", "double"):
            raise HTTPException(400, "format must be single|double")
        doc = await query("meta",
                          ["detail", "--format", format, "--pokemon", str(pokemon)[:200],
                           "--output", "json"])
        try:
            return await asyncio.to_thread(mappers.map_detail, _raw_or_error(doc))
        except mappers.MappingError as e:
            # A panel name the dex snapshot can't resolve (meta refreshed ahead of the dex).
            # Surface a structured error instead of a bare 500 the UI can't distinguish.
            raise HTTPException(502, {"error": {"code": "not_found", "message": str(e)}})

    @app.get("/api/meta/trend")
    async def meta_trend(format: str = "single"):
        if format not in ("single", "double"):
            raise HTTPException(400, "format must be single|double")

        def _load() -> Any:
            # Read + map off the event loop, and reuse the mapped DTO until the file's mtime
            # changes (a whole-season trend file is re-read + re-mapped on every request
            # otherwise, blocking the loop each time).
            current = json.loads((META_DATA / "current.json").read_text(encoding="utf-8"))
            season = current["current"]["season"]
            path = META_DATA / f"trend_{season}_{format}.json"
            if not path.exists():
                return None
            mtime = path.stat().st_mtime
            cached = trend_cache.get(format)
            if cached is None or cached[0] != mtime:
                cached = (mtime, mappers.map_trend(
                    json.loads(path.read_text(encoding="utf-8"))))
                trend_cache[format] = cached
            return cached[1]

        dto = await asyncio.to_thread(_load)
        if dto is None:
            raise HTTPException(404, f"no trend store for {format}")
        return dto

    @app.get("/api/meta/usage-trend")
    async def meta_usage_trend(format: str, pokemon: str):
        if format not in ("single", "double"):
            raise HTTPException(400, "format must be single|double")
        slug = str(pokemon)[:200]

        def _load() -> Any:
            current = json.loads((META_DATA / "current.json").read_text(encoding="utf-8"))
            season = current["current"]["season"]
            path = META_DATA / f"usage_trend_{season}_{format}.json"
            if not path.exists():
                return None
            mtime = path.stat().st_mtime
            cached = usage_trend_cache.get(format)
            if cached is None or cached[0] != mtime:
                cached = (
                    mtime,
                    json.loads(path.read_text(encoding="utf-8")),
                    {},
                )
                usage_trend_cache[format] = cached
            if slug not in cached[1].get("pokemon", {}):
                return None
            if slug not in cached[2]:
                cached[2][slug] = mappers.map_usage_trend(cached[1], slug)
            return cached[2][slug]

        try:
            dto = await asyncio.to_thread(_load)
        except mappers.MappingError as exc:
            raise HTTPException(502, {"error": {"code": "not_found",
                                                "message": str(exc)}}) from exc
        if dto is None:
            raise HTTPException(404, f"no usage trend for {pokemon} in {format}")
        return dto

    @app.get("/api/meta/ko-trend")
    async def meta_ko_trend(format: str, pokemon: str):
        """History for the KO panels. Its own store because the KO axis is captured on its own
        clock — a single period list cannot describe both axes truthfully."""
        if format not in ("single", "double"):
            raise HTTPException(400, "format must be single|double")
        slug = str(pokemon)[:200]

        def _load() -> Any:
            current = json.loads((META_DATA / "current.json").read_text(encoding="utf-8"))
            season = current["current"]["season"]
            path = META_DATA / f"ko_trend_{season}_{format}.json"
            if not path.exists():
                return None
            mtime = path.stat().st_mtime
            cached = ko_trend_cache.get(format)
            if cached is None or cached[0] != mtime:
                cached = (mtime, json.loads(path.read_text(encoding="utf-8")), {})
                ko_trend_cache[format] = cached
            if slug not in cached[1].get("pokemon", {}):
                return None
            if slug not in cached[2]:
                cached[2][slug] = mappers.map_ko_trend(cached[1], slug)
            return cached[2][slug]

        try:
            dto = await asyncio.to_thread(_load)
        except mappers.MappingError as exc:
            raise HTTPException(502, {"error": {"code": "not_found",
                                                "message": str(exc)}}) from exc
        if dto is None:
            raise HTTPException(404, f"no KO trend for {pokemon} in {format}")
        return dto

    @app.get("/api/meta/ko")
    async def meta_ko(format: str, pokemon: str):
        """The KO axis for one Pokemon. A SEPARATE file family from ranking/details with its own
        snapshot clock, so it is its own endpoint rather than another panel on /meta/detail."""
        if format not in ("single", "double"):
            raise HTTPException(400, "format must be single|double")
        slug = str(pokemon)[:200]

        def _load() -> Any:
            current = json.loads((META_DATA / "current.json").read_text(encoding="utf-8"))
            season = current["current"]["season"]
            path = META_DATA / f"ko_{season}_{format}.json"
            if not path.exists():
                return None
            mtime = path.stat().st_mtime
            rk_path = META_DATA / f"ranking_{season}_{format}.json"
            rk_mtime = rk_path.stat().st_mtime if rk_path.exists() else 0.0
            cache_key = (mtime, rk_mtime)
            cached = ko_cache.get(format)
            if cached is None or cached[0] != cache_key:
                doc = json.loads(path.read_text(encoding="utf-8"))
                by_slug = {r.get("slug") or mappers.slugify(r["pokemon_en"]): r
                           for r in doc.get("rows") or []}
                ranks = _usage_ranks(season, format)
                ko_idx = mappers.build_ko_index(doc, ranks)
                cached = (cache_key, doc, by_slug, {}, ko_idx, ranks)
                ko_cache[format] = cached
            row = cached[2].get(slug)
            if row is None:
                return None
            if slug not in cached[3]:
                cached[3][slug] = mappers.map_ko(cached[1], row, cached[5], ko_index=cached[4])
            return cached[3][slug]

        try:
            dto = await asyncio.to_thread(_load)
        except mappers.MappingError as exc:
            raise HTTPException(502, {"error": {"code": "not_found",
                                                "message": str(exc)}}) from exc
        if dto is None:
            raise HTTPException(404, f"no KO data for {pokemon} in {format}")
        return dto

    def _top_meta(format: str) -> dict[str, Any] | None:
        """Both Top Meta scopes for one format, recomputed only when the shipped table or the in-game
        snapshot it is compared with changes. The comparison itself is the team skill's."""
        current = json.loads((META_DATA / "current.json").read_text(encoding="utf-8"))["current"]
        season, rule = current["season"], current["rule"]
        table = mappers._topmeta_mod().table_path(format, rule)
        if not table.exists():
            return None
        inputs = (table, META_DATA / f"ranking_{season}_{format}.json",
                  META_DATA / f"details_{season}_{format}.json")
        stamp = tuple(p.stat().st_mtime if p.exists() else None for p in inputs)
        cached = top_meta_cache.get(format)
        if cached is None or cached[0] != stamp:
            docs = mappers.top_meta_docs(format, META_DATA, season, rule)
            cached = (stamp, {"docs": docs, "ranking": {}, "detail": {}})
            top_meta_cache[format] = cached
        return cached[1] if cached[1]["docs"] is not None else None

    @app.get("/api/meta/field-buckets")
    async def meta_field_buckets(format: str = "double"):
        if format not in ("single", "double"):
            raise HTTPException(400, "format must be single|double")

        def _load() -> Any:
            current = json.loads((META_DATA / "current.json").read_text(encoding="utf-8"))["current"]
            return mappers.build_field_buckets_dto(format, current.get("rule"))

        return await asyncio.to_thread(_load)

    @app.get("/api/meta/top-ranking")
    async def meta_top_ranking(format: str, scope: str = "season"):
        if format not in ("single", "double") or scope not in ("season", "rule", "high"):
            raise HTTPException(400, "format must be single|double and scope season|rule|high")

        def _load() -> Any:
            state = _top_meta(format)
            if state is None:
                return None
            if scope not in state["ranking"]:
                state["ranking"][scope] = mappers.map_top_ranking(
                    state["docs"][scope], state["docs"]["slug_of"])
            return state["ranking"][scope]

        try:
            dto = await asyncio.to_thread(_load)
        except mappers.MappingError as exc:
            raise HTTPException(502, {"error": {"code": "not_found", "message": str(exc)}}) from exc
        if dto is None:
            raise HTTPException(404, f"no Top Meta table for {format}")
        return dto

    @app.get("/api/meta/top-detail")
    async def meta_top_detail(format: str, pokemon: str):
        if format not in ("single", "double"):
            raise HTTPException(400, "format must be single|double")
        slug = str(pokemon)[:200]

        def _load() -> Any:
            state = _top_meta(format)
            if state is None:
                return None
            name = state["docs"]["by_slug"].get(slug)
            if name is None:
                return None
            if slug not in state["detail"]:
                docs = state["docs"]
                state["detail"][slug] = mappers.map_top_detail(
                    docs["season"], docs["rule"], name, docs["slug_of"], docs.get("high"))
            return state["detail"][slug]

        try:
            dto = await asyncio.to_thread(_load)
        except mappers.MappingError as exc:
            raise HTTPException(502, {"error": {"code": "not_found", "message": str(exc)}}) from exc
        if dto is None:
            raise HTTPException(404, f"no Top Meta data for {pokemon} in {format}")
        return dto

    @app.get("/api/meta/facets")
    async def meta_facets(format: str):
        """Inverted index for the filter rail. Built once per format and cached on the shipped
        files' mtimes: the per-pokemon detail files are lazy, so answering "which mons run Choice
        Scarf" from the client would otherwise cost one fetch per roster entry."""
        if format not in ("single", "double"):
            raise HTTPException(400, "format must be single|double")

        def _load() -> Any:
            current = json.loads((META_DATA / "current.json").read_text(encoding="utf-8"))
            season = current["current"]["season"]
            rule = current["current"]["rule"]
            details_path = META_DATA / f"details_{season}_{format}.json"
            ko_path = META_DATA / f"ko_{season}_{format}.json"
            if not details_path.exists():
                return None
            stamp = (details_path.stat().st_mtime,
                     ko_path.stat().st_mtime if ko_path.exists() else 0.0)
            cached = facets_cache.get(format)
            if cached is None or cached[0] != stamp:
                details = json.loads(details_path.read_text(encoding="utf-8")).get("rows") or []
                ko_rows = (json.loads(ko_path.read_text(encoding="utf-8")).get("rows") or []
                           if ko_path.exists() else [])
                dto = {"season": season, "rule": rule, "format": format,
                       "facets": mappers.build_facets(details, ko_rows)}
                cached = (stamp, dto)
                facets_cache[format] = cached
            return cached[1]

        dto = await asyncio.to_thread(_load)
        if dto is None:
            raise HTTPException(404, f"no metagame data for {format}")
        return dto

    # -- calc --------------------------------------------------------------------------

    # Forwarded verbatim to the calc CLI; anything else in the body is dropped. `switch_in_drops`
    # belongs here because a tuning frame turns it off to stay history-free, and silently dropping it
    # made the in-page quick solve disagree with the `tune` operator on every Intimidate defender.
    CALC_REQUEST_KEYS = ("attacker", "defender", "move", "field", "switch_in_drops")

    @app.post("/api/calc/damage")
    async def calc_damage(body: dict):
        payload = json.dumps({k: body[k] for k in CALC_REQUEST_KEYS if k in body},
                             ensure_ascii=False)
        doc = await query("calc", ["one"], payload)
        return mappers.map_damage(_raw_or_error(doc))

    @app.post("/api/calc/inference")
    async def calc_inference(body: dict):
        from .inference_tools import run
        return _raw_or_error(await run(pool, body))

    @app.get("/api/meta/inference-prior")
    async def meta_inference_prior(pokemon: str, format: str):
        if not pokemon or len(pokemon) > 200 or format not in ("single", "double"):
            raise HTTPException(400, "pokemon and format required")
        return _raw_or_error(await query("meta", ["inference-prior", "--pokemon=" + pokemon, "--format", format]))

    @app.post("/api/calc/speedline")
    async def calc_speedline(body: dict):
        doc = await query("speedline", ["one"], json.dumps(body, ensure_ascii=False))
        return mappers.map_speedline(_raw_or_error(doc))

    @app.post("/api/calc/batch")
    async def calc_batch(body: dict):
        # One attacker's several moves × several defenders, dispatched as ONE fault-isolated batch
        # (the calc CLI's `batch` command reuses a single loaded engine) instead of N×M requests.
        items = body.get("items")
        if not isinstance(items, list) or not items:
            raise HTTPException(400, "items required")
        if len(items) > 240:
            raise HTTPException(413, "too many items")
        # Keep the input→result position contract: a non-object item can't be sent to the engine, so
        # it gets a bad_input error IN ITS OWN SLOT instead of being dropped (which would shift every
        # later result onto the wrong request cell — external audit 2026-07-14).
        valid = [(i, {k: it[k] for k in CALC_REQUEST_KEYS if k in it})
                 for i, it in enumerate(items) if isinstance(it, dict)]
        doc = await query("calc", ["batch"], json.dumps([v[1] for v in valid], ensure_ascii=False))
        if not isinstance(doc, list) or len(doc) != len(valid):
            raise HTTPException(502, {"error": {"code": "bad_input",
                                     "message": "calc batch produced a mismatched array"}})
        # Each engine result is a success (mapped) or the uniform error shape (one bad cell never
        # fails the grid); bad_input fills the slots that never reached the engine.
        out: list[Any] = [_BAD_INPUT_ITEM for _ in items]
        for (orig_i, _), res in zip(valid, doc):
            out[orig_i] = res if (isinstance(res, dict) and res.get("error")) \
                else mappers.map_damage(res)
        return out

    @app.post("/api/calc/speedbatch")
    async def calc_speedbatch(body: dict):
        # A whole speed ladder (my mon + opponents) resolved in ONE fault-isolated speedline batch
        # (the speed tool's tier list + the tune tool never fire per-mon round-trips).
        items = body.get("items")
        if not isinstance(items, list) or not items:
            raise HTTPException(400, "items required")
        if len(items) > 240:
            raise HTTPException(413, "too many items")
        keys = ("name", "nature", "sps", "ivs", "boosts", "ability", "item", "status", "field")
        # Same position contract as /calc/batch: bad items get bad_input in place, never dropped.
        valid = [(i, {k: it[k] for k in keys if k in it})
                 for i, it in enumerate(items) if isinstance(it, dict)]
        doc = await query("speedline", ["batch"], json.dumps([v[1] for v in valid], ensure_ascii=False))
        if not isinstance(doc, list) or len(doc) != len(valid):
            raise HTTPException(502, {"error": {"code": "bad_input",
                                     "message": "speedline batch produced a mismatched array"}})
        out: list[Any] = [_BAD_INPUT_ITEM for _ in items]
        for (orig_i, _), res in zip(valid, doc):
            out[orig_i] = res if (isinstance(res, dict) and res.get("error")) \
                else mappers.map_speedline(res)
        return out

    # -- team: opponent matchup cache (KO matrix + derived check grid) -------------------

    # One load of the ~40 MB opponent cache serves every lean view, as build_projection's release
    # export does: a page asks for two or three views at once (the matchup page: ko + sets), and
    # each used to parse and re-validate the whole file on its own. The full matrix behind
    # `details` (~15 MB mapped per format) stays on demand rather than resident for both formats.
    oppcache_locks = {"single": threading.Lock(), "double": threading.Lock()}
    lean_oppviews = ("checks", "ko", "sets")

    def _oppcache_hit(key: str, mtime: float) -> tuple[Any, bytes | None] | None:
        cached = oppcache_cache.get(key)
        if cached is None or cached[0] != mtime:
            return None
        expiry = cached[1].get("teamEvidenceExpiresAt")
        if expiry is not None and datetime.now(timezone.utc) >= datetime.fromisoformat(expiry):
            return None
        return cached[1], cached[2]

    def _store_oppview(key: str, mtime: float, view: str, dto: Any) -> tuple[Any, bytes | None]:
        # A lean view is fetched whole and often, so keep its JSON body rendered once -- the bytes
        # JSONResponse renders, as a release serves a prebuilt file. Re-encoding the ~3 MB ko grid
        # through FastAPI cost ~280 ms per request. The full matrix is only ever sliced (details).
        body = JSONResponse(dto).body if view in lean_oppviews else None
        oppcache_cache[key] = (mtime, dto, body)
        return dto, body

    def _map_oppview(cache: dict, view: str) -> Any:
        if view == "checks":
            return mappers.map_oppcheck_grid(cache, mappers.derive_oppcheck_grid(cache))
        if view == "ko":
            return mappers.map_oppko_grid(cache)
        if view == "sets":
            return mappers.map_oppsets(cache)
        return mappers.map_oppcache(cache)

    def oppcache_view(fmt: str, view: str) -> tuple[Any, bytes | None] | None:
        """(mapped DTO, rendered body for a lean view) of the current rule's opponent cache, or None
        when it has not been built; "matrix" backs details. Reused until the file's mtime changes
        or its team evidence expires."""
        current = json.loads((META_DATA / "current.json").read_text(encoding="utf-8"))
        rule = current["current"]["rule"]        # the opponent cache is keyed by RULE
        path = META_DATA.parent.parent / "pokemon-champions-team" / "data" \
            / "opponent_cache" / f"{rule}_{fmt}.json"
        if not path.exists():
            return None
        key = f"{fmt}:{view}"
        mtime = path.stat().st_mtime
        hit = _oppcache_hit(key, mtime)
        if hit is not None:
            return hit
        with oppcache_locks[fmt]:     # a concurrent view request waits for this load, not repeats it
            hit = _oppcache_hit(key, mtime)
            if hit is not None:
                return hit
            cache = mappers.load_oppcache(fmt, rule)
            # The requested view reports its own failure; the others are best-effort.
            out = _store_oppview(key, mtime, view, _map_oppview(cache, view))
            # Skip eagerly deriving/serializing multi-MB `ko`/`checks` grids when only `sets` was
            # requested under the desktop shell (which disables `/matchup`; they still lazy-load on demand).
            eager_others = (
                ()
                if view == "sets" and runtime_extra and runtime_extra.get("shell") == "desktop"
                else lean_oppviews
            )
            for other in eager_others:
                if other == view or _oppcache_hit(f"{fmt}:{other}", mtime) is not None:
                    continue
                try:
                    _store_oppview(f"{fmt}:{other}", mtime, other, _map_oppview(cache, other))
                except Exception:  # noqa: BLE001 - left unmapped: its own request maps and reports
                    pass
            return out

    @app.get("/api/team/oppcache")
    async def team_oppcache(format: str = "single", view: str = "matrix", species: str | None = None):
        if format not in ("single", "double"):
            raise HTTPException(400, "format must be single|double")
        if view not in ("matrix", "ko", "checks", "sets", "details"):
            raise HTTPException(400, "view must be matrix|ko|checks|sets|details")
        if view == "details" and not species:
            raise HTTPException(400, "species is required for details")

        def _load() -> Any:
            # Read + map off the event loop (mapping the grid and deriving checks is not cheap).
            hit = oppcache_view(format, "matrix" if view == "details" else view)
            if hit is None:
                return None
            dto, body = hit
            if view == "details":
                return mappers.map_oppdetails(dto, species)
            return Response(body, media_type="application/json") if body is not None else dto

        try:
            dto = await asyncio.to_thread(_load)
        except (RuntimeError, ValueError) as exc:
            # StaleCacheError is a RuntimeError; an older cache without check_matrix fails
            # derivation with ValueError. Both are deploy/update-state problems with the same
            # operator action, not opaque application crashes.
            if "opponent cache" not in str(exc):
                raise
            raise HTTPException(503, str(exc)) from exc
        if dto is None:
            raise HTTPException(404, f"no opponent cache for {format}")
        return dto

    # -- team (batched session, raw passthrough in P0) ----------------------------------

    @app.post("/api/team/session")
    async def team_session(body: dict):
        ops = body.get("ops")
        if not isinstance(ops, list) or not ops:
            raise HTTPException(400, "ops required")
        session_id = body.get("session")
        run_store = store
        revision = None
        if session_id is not None:
            if not isinstance(session_id, str) or not session_id:
                raise HTTPException(400, "session must be a session id")
            try:
                revision = run_store.get_session(session_id)["revision"]
            except NotFound:
                raise HTTPException(404, "session not found")
            if activity.get(session_id, {}).get("state") == "running":
                raise HTTPException(409, "an operator is already running for this session")
        for op in ops:
            if not isinstance(op, dict) or not isinstance(op.get("op"), str) or op["op"] not in TEAM_OPS:
                raise HTTPException(400, "op not allowed")
            if any(k in op for k in ("out", "spec")):
                raise HTTPException(400, "client file output and nested specs are not accepted; save the returned JSON locally")
        label = " + ".join(str(op["op"]) for op in ops)
        run = {"op": label, "state": "running", "startedAt": _iso(time.time()), "started": time.time()}
        lease = object()
        active_runs.add(lease)
        ok = False
        try:
            if session_id:
                activity[session_id] = run
                publish("activity", {"sessionId": session_id})
            inputs: list[dict[str, bytes]] = []
            spec_ops: list[dict] = []
            for i, op in enumerate(ops):
                out = dict(op)
                materialized: dict[str, bytes] = {}
                for field in TEAM_FILE_FIELDS:
                    value = out.get(field)
                    if value is None:
                        continue
                    if not isinstance(value, (dict, list)):
                        raise HTTPException(400, f"ops[{i}].{field} must be inline JSON, not a path")
                    materialized[field] = json.dumps(value, ensure_ascii=False).encode("utf-8")
                spec_ops.append(out)
                inputs.append(materialized)
            spec_json = json.dumps(spec_ops, ensure_ascii=False, separators=(",", ":"))
            doc = await asyncio.to_thread(
                pool.request_json, "team", ["session", "--spec", "-"], spec_json, TEAM_TIMEOUT)
            if not isinstance(doc, list) or len(doc) != len(ops):
                raise HTTPException(502, "operator returned an incomplete batch")
            if session_id:
                groups = [gate_artifacts(op, materialized, row) for op, materialized, row in zip(ops, inputs, doc)]
                events = iter(run_store.append_artifacts(
                    session_id, [pair for group in groups for pair in group], revision, deduplicate=True))
                for group, row in zip(groups, doc):
                    appended = [event for _ in group if (event := next(events, None)) is not None]
                    if appended and isinstance(row, dict):
                        row["artifacts"] = [{key: event[key] for key in ("kind", "artifactHash", "revision")}
                                            for event in appended]
            ok = all(isinstance(row, dict) and row.get("error") is None and row.get("result") is not None for row in doc)
            return doc
        except NotFound as exc:
            raise HTTPException(404, "session not found") from exc
        except Conflict as exc:
            raise HTTPException(409, {"expected": exc.expected, "actual": exc.actual,
                                      "message": "session changed while the operator ran; re-read before running again"}) from exc
        finally:
            active_runs.discard(lease)
            # A deleted session has already removed its activity; never resurrect it or read it by id.
            if session_id and activity.get(session_id) is run:
                if ok:
                    activity.pop(session_id, None)
                else:
                    run.update(state="failed", ended=time.time())
                publish("activity", {"sessionId": session_id})

    @app.post("/api/local/cli-op")
    async def local_cli_op(request: Request):
        """Local-only CLI reuse endpoint (frontend/design.md §4.1).

        Never mounted in `online/server.py`. Strictly requires BOTH loopback bind/origin AND the
        user-private `X-PCUI-Secret` (blocking browser access and non-loopback binds), checks
        protocol/workspace/data/dex/calc identity, and accepts ONLY whitelisted read-only operators
        with bounded inline JSON payloads.
        """
        client_host = (request.client.host if request.client else "").strip().lower()
        if (
            allow_any_host
            or not security.host_allowed(request.headers.get("host"))
            or (client_host and client_host not in ("127.0.0.1", "::1", "localhost", "testclient"))
        ):
            raise HTTPException(
                403,
                {"error": {"code": "loopback_required", "message": "/api/local/cli-op is restricted to loopback binds"}},
            )
        if not security.is_cli(request.headers.get("x-pcui-secret")):
            raise HTTPException(
                403,
                {"error": {"code": "forbidden", "message": "local CLI authorization required"}},
            )
        raw_body = await request.body()
        if len(raw_body) > LOCAL_CLI_OP_MAX_BYTES:
            raise HTTPException(
                413,
                {"error": {"code": "body_too_large", "limit": LOCAL_CLI_OP_MAX_BYTES}},
            )
        try:
            body = json.loads(raw_body.decode("utf-8"))
        except Exception:
            raise HTTPException(
                400,
                {"error": {"code": "bad_input", "message": "invalid JSON body"}},
            ) from None
        is_batch = isinstance(body, dict) and "ops" in body
        op: str | None = None
        clean_ops: list[dict[str, Any]]
        try:
            if is_batch:
                clean_ops, identity = validate_cli_session_request(body)
            else:
                op, params, identity = validate_cli_op_request(body)
                # Defensive ordering: `op` is placed LAST even though `validate_cli_op_request`
                # already rejects `"op"` inside `params`.
                clean_ops = [{**params, "op": op}]
        except LocalReuseError as exc:
            raise HTTPException(
                exc.status,
                {"error": {"code": exc.code, "message": str(exc)}},
            ) from None

        caps = await assembled_capabilities()
        live_dex_digest = await asyncio.to_thread(dex_data_digest)
        server_ws_id = workspace.identity if workspace is not None else None
        mismatches = verify_server_identity(
            identity,
            caps,
            server_workspace_id=server_ws_id,
            server_dex_digest=live_dex_digest,
        )
        env = caps.get("environment") or {}
        expected_summary = {
            "webProtocolVersion": caps.get("webProtocolVersion"),
            "deploymentId": caps.get("deploymentId"),
            "season": env.get("season"),
            "rule": env.get("rule"),
            "calcEngineDigest": env.get("calcEngineDigest"),
            "sourceFingerprints": env.get("sourceFingerprints"),
            "dexDataDigest": live_dex_digest,
            **({"workspaceId": server_ws_id} if server_ws_id is not None else {}),
        }
        if mismatches:
            raise HTTPException(
                409,
                {
                    "error": {
                        "code": "identity_mismatch",
                        "message": "local daemon identity does not match caller",
                        "mismatches": mismatches,
                        "expected": expected_summary,
                    }
                },
            )

        spec_json = json.dumps(clean_ops, ensure_ascii=False, separators=(",", ":"))
        try:
            doc = await asyncio.to_thread(
                pool.request_json, "team", ["session", "--spec", "-"], spec_json, TEAM_TIMEOUT,
            )
        except WorkerTimeoutError as exc:
            raise HTTPException(504, {"error": {"code": "timeout", "message": str(exc)}}) from None
        except WorkerError as exc:
            raise HTTPException(502, {"error": {"code": "worker_failed", "message": str(exc)}}) from None
        except (json.JSONDecodeError, ValueError):
            raise HTTPException(
                502,
                {"error": {"code": "bad_gateway", "message": "team operator produced no parseable output"}},
            ) from None
        if (
            not isinstance(doc, list)
            or len(doc) != len(clean_ops)
            or any(not isinstance(item, dict) for item in doc)
        ):
            raise HTTPException(
                502,
                {"error": {"code": "bad_gateway", "message": "operator returned an incomplete response"}},
            )
        if is_batch:
            return {
                "ok": True,
                "ops": [step["op"] for step in clean_ops],
                "identity": expected_summary,
                "entries": doc,
            }
        return {"ok": True, "op": op, "identity": expected_summary, "entry": doc[0]}

    @app.post("/api/team/code")
    async def team_code_import(body: dict):
        from .team_code import resolve
        return await asyncio.to_thread(resolve, body)

    @app.post("/api/team/ocr")
    async def team_ocr_import(request: Request, body: dict):
        from .team_ocr import resolve
        if "application/x-ndjson" not in request.headers.get("accept", ""):
            return await asyncio.to_thread(resolve, body)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue()

        def push(kind: str, event: dict) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, (kind, json.dumps(event, ensure_ascii=False)))

        async def run_worker() -> None:
            try:
                result = await asyncio.to_thread(
                    resolve, body, None, lambda stage: push("report", {"type": "report", "report": {"stage": stage}}))
            except HTTPException as exc:
                push("error", {"type": "error", "status": exc.status_code, "detail": exc.detail})
            except Exception:
                push("error", {"type": "error", "status": 500, "detail": {"error": {"code": "unsolved_team", "message": "OCR failed"}}})
            else:
                push("done", {"type": "done", "result": result})

        asyncio.create_task(run_worker())

        async def events():
            yield '{"type":"progress"}\n'
            while True:
                try:
                    kind, line = await asyncio.wait_for(queue.get(), timeout=5.0)
                except asyncio.TimeoutError:
                    yield '{"type":"progress"}\n'
                    continue
                yield line + "\n"
                if kind in ("done", "error"):
                    break

        return StreamingResponse(events(), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.post("/api/team/matchup")
    async def actual_team_matchup(body: dict):
        """Actual registered sets versus a caller-selected top-K (1..60).

        This narrower endpoint exists alongside the developer-oriented session surface so both
        runtimes expose one validated UI contract, including free-form text parsing.
        """
        try:
            return await asyncio.to_thread(run_actual_matchup, pool, body)
        except MatchupInputError as exc:
            raise HTTPException(400, exc.detail()) from exc
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(500, "actual matchup calculation failed") from exc

    @app.post("/api/team/tune")
    async def team_tune(body: dict):
        """Authoritative SP cliff calculation over a path-free team + benchmark request."""
        try:
            return await asyncio.to_thread(run_team_tune, pool, body)
        except TuneInputError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(500, "team tune calculation failed") from exc

    @app.post("/api/team/tune/frontier")
    async def team_tune_frontier(body: dict):
        """66-SP speed-conditioned decomposable Pareto frontier scan and Flip Ledger."""
        try:
            return await asyncio.to_thread(run_team_tune_frontier, pool, body)
        except TuneInputError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(500, "team tune frontier calculation failed") from exc

    # -- sessions / artifacts ------------------------------------------------------------

    @app.post("/api/sessions")
    async def create_session(body: dict | None = None):
        try:
            session = store.create_session((body or {}).get("meta"))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        publish("session", {"sessionId": session["id"], "change": "created"})
        return session

    @app.get("/api/sessions")
    async def list_sessions(limit: int | None = None, prioritize_decisions: bool = False,
                            archived: str = "exclude"):
        if limit is not None and not 1 <= limit <= 50:
            raise HTTPException(400, "limit must be between 1 and 50")
        if archived not in ("exclude", "include", "only"):
            raise HTTPException(400, "archived must be exclude, include or only")
        return [live_view(view) for view in store.list_session_views(limit, prioritize_decisions, archived)]

    @app.get("/api/sessions/overview")
    async def session_overview(team_id: str | None = None):
        overview = store.session_overview(team_id)
        overview["sessions"] = [live_view(view) for view in overview["sessions"]]
        return overview

    @app.get("/api/sessions/{session_id}")
    async def get_session(session_id: str):
        try:
            out = store.get_session_view(session_id)
        except NotFound:
            raise HTTPException(404, "session not found")
        return live_view(out)

    @app.post("/api/sessions/{session_id}/title")
    async def rename_session(session_id: str, body: dict):
        title = body.get("title")
        if title is not None and (not isinstance(title, str) or len(title) > 200):
            raise HTTPException(400, "title must be a string of at most 200 characters")
        try:
            store.set_title(session_id, title)
        except NotFound:
            raise HTTPException(404, "session not found")
        publish("session", {"sessionId": session_id, "change": "updated"})
        return live_view(store.get_session_view(session_id))

    @app.post("/api/sessions/{session_id}/archive")
    async def archive_session(session_id: str, body: dict):
        if not isinstance(body.get("archived"), bool):
            raise HTTPException(400, "archived (bool) required")
        try:
            store.set_archived(session_id, body["archived"])
        except NotFound:
            raise HTTPException(404, "session not found")
        publish("session", {"sessionId": session_id, "change": "updated"})
        return live_view(store.get_session_view(session_id))

    @app.delete("/api/sessions/{session_id}")
    async def delete_session(session_id: str):
        try:
            store.delete_session(session_id)
        except NotFound:
            raise HTTPException(404, "session not found")
        activity.pop(session_id, None)
        waiters.pop(session_id, None)
        picked.pop(session_id, None)
        publish("session", {"sessionId": session_id, "change": "deleted"})
        return {"ok": True}

    diagnosis_reports: OrderedDict[tuple[str, str], dict] = OrderedDict()

    @app.get("/api/sessions/{session_id}/diagnose")
    async def session_diagnosis(session_id: str):
        """The session's latest diagnosis as the same report the online diagnose page renders:
        the operator's facts, the team it read, and that team's legality checked now."""
        try:
            source_store = store
            pair = source_store.artifact_pair(session_id, "diagnose", "team")
        except NotFound:
            raise HTTPException(404, "session not found")
        if pair is None:
            raise HTTPException(404, "this session has no diagnosis")
        try:
            raw = json.loads(pair["output"]["raw_payload"])
            team = json.loads(pair["input"]["raw_payload"]) if pair["input"] else pair["meta"].get("team")
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, "the diagnosis artifact is not readable") from exc
        if not isinstance(raw, dict) or not isinstance(team, dict):
            raise HTTPException(422, "the diagnosis has no team to report on")
        team_hash = hashlib.sha256(json.dumps(team, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        key = (pair["output"]["hash"], team_hash)
        if key not in diagnosis_reports:
            legality = await asyncio.to_thread(validate_team, pool, team)
            if source_store is not store:
                raise HTTPException(409, "workspace changed while validating the diagnosis")
            diagnosis_reports[key] = mappers.map_diagnose_report(team, legality, raw)
        report = diagnosis_reports[key]
        diagnosis_reports.move_to_end(key)
        while len(diagnosis_reports) > 32:
            diagnosis_reports.popitem(last=False)
        return report

    @app.get("/api/sessions/{session_id}/wait")
    async def wait_for_reader(session_id: str, kinds: str = ",".join(PANEL_KINDS), after: int = 0,
                              timeout: float = WAIT_POLL_SECONDS):
        """Long-poll for the reader's next move: return once an artifact of `kinds` has sequence
        >= `after`, or `timeout` after up to one poll. While an assistant polls, its session shows
        it waiting, so the panel can say the assistant will continue on its own."""
        wanted = [kind for kind in kinds.split(",") if kind]
        if not wanted or any(kind not in PANEL_KINDS for kind in wanted):
            raise HTTPException(400, "kinds must be decision and/or intake-answer")
        if not math.isfinite(timeout):
            raise HTTPException(400, "timeout must be finite")
        timeout = max(1.0, min(float(timeout), WAIT_POLL_SECONDS))
        source_store = store

        def ready() -> dict | None:
            if source_store is not store:
                raise HTTPException(409, "workspace changed while waiting")
            store.get_session(session_id)
            rows = store.changes_since_revision(session_id, after)
            return next((row for row in reversed(rows) if row["kind"] in wanted), None)

        def settle(hit: dict | None):
            if hit:
                picked[session_id] = max(picked.get(session_id, -1), hit["sequence"])
                waiters.pop(session_id, None)
                publish("activity", {"sessionId": session_id})
            return {"status": "ready", **hit} if hit else {"status": "timeout"}

        try:
            hit = ready()
        except NotFound:
            raise HTTPException(404, "session not found")
        if hit:
            return settle(hit)
        now = time.time()
        previous = waiters.get(session_id, {})
        announce = previous.get("until", 0) <= now or now - previous.get("notified", 0) >= 10
        waiters[session_id] = {"kinds": wanted, "until": now + timeout + WAIT_GRACE_SECONDS,
                               "notified": now if announce else previous["notified"]}
        if announce:
            publish("activity", {"sessionId": session_id})
        loop_ref.setdefault("loop", asyncio.get_running_loop())
        waker = asyncio.Event()
        wakers.setdefault(session_id, set()).add(waker)
        try:
            await asyncio.wait_for(waker.wait(), timeout)
        except asyncio.TimeoutError:
            pass
        finally:
            wakers.get(session_id, set()).discard(waker)
        try:
            return settle(ready())
        except NotFound:
            raise HTTPException(404, "session not found")

    @app.post("/api/sessions/{session_id}/artifacts")
    async def append_artifact(session_id: str, body: dict):
        kind = str(body.get("kind", ""))
        payload = body.get("payload")
        revision = body.get("revision")
        if not kind or not isinstance(payload, str) or not isinstance(revision, int):
            raise HTTPException(400, "kind, payload (string), revision (int) required")
        if kind == "answer-audit":
            raise HTTPException(400, "answer-audit is legacy read-only; use explicit delivery instead")
        if kind == "delivery":
            from .session_views import validate_delivery_payload
            try:
                sess = store.get_session(session_id)
            except NotFound:
                raise HTTPException(404, "session not found")
            if sess["revision"] != revision:
                changes = store.changes_since_revision(session_id, revision)
                raise HTTPException(409, {"expected": revision, "actual": sess["revision"],
                                          "changedKinds": list(dict.fromkeys(e["kind"] for e in changes))})
            try:
                parsed = json.loads(payload)
            except ValueError:
                raise HTTPException(400, "delivery payload must be valid JSON")
            err = validate_delivery_payload(parsed, heads=sess["heads"], expected_revision=revision)
            if err:
                raise HTTPException(400, err)
        try:
            return store.append_artifact(session_id, kind, payload.encode("utf-8"), revision)
        except NotFound:
            raise HTTPException(404, "session not found")
        except Conflict as c:
            changes = store.changes_since_revision(session_id, c.expected)
            raise HTTPException(409, {"expected": c.expected, "actual": c.actual,
                                      "changedKinds": list(dict.fromkeys(
                                          row["kind"] for row in changes)),
                                      "changes": changes,
                                      "session": store.get_session(session_id)})

    @app.get("/api/artifacts/{artifact_hash}")
    async def get_artifact(artifact_hash: str):
        try:
            a = store.get_artifact(artifact_hash)
        except NotFound:
            raise HTTPException(404, "artifact not found")
        return Response(content=a["payload"], media_type="application/json",
                        headers={"X-Artifact-Kind": a["kind"]})

    # -- SSE -----------------------------------------------------------------------------

    @app.get("/api/events")
    async def events():
        loop_ref["loop"] = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue()
        subscribers.add(q)

        async def stream():
            try:
                yield f"retry: {SSE_RETRY_MS}\nevent: hello\ndata: {{}}\n\n"
                while True:
                    try:
                        name, event = await asyncio.wait_for(q.get(), SSE_PING_SECONDS)
                    except asyncio.TimeoutError:
                        # Named so the page sees it: a stream that stops pinging is dead even when
                        # the browser has not noticed, and the page reconnects and re-reads.
                        yield "event: ping\ndata: {}\n\n"
                        continue
                    head = f"event: {name}\n" if name else ""
                    yield f"{head}data: {json.dumps(event, ensure_ascii=False)}\n\n"
            finally:
                subscribers.discard(q)

        return StreamingResponse(stream(), media_type="text/event-stream")

    replay_handles: dict[str, Any] | None = None
    local_stream_handles: dict[str, Any] | None = None
    if replay_enabled:
        try:
            from .online.replay_routes import install_replay_routes
            from .replay_stream_routes import install_local_replay_stream_routes
            from .replay.session_store import ReplaySessionStore
        except ModuleNotFoundError as exc:
            if exc.name and exc.name.startswith((
                "pcui.replay", "pcui.replay_stream_routes", "pcui.online.replay_routes",
            )):
                raise RuntimeError(
                    "private replay modules are not included in this public build "
                    "(disable enable_replay / PCUI_ENABLE_REPLAY_API)"
                ) from None
            raise

        # Single-user Console: a battle stays open in the workbench for hours (live capture, then
        # review), so sessions only leave by LRU, not by the public API's 30-minute idle expiry.
        def _update_capture_archive(session, result):
            manager = local_stream_handles and local_stream_handles["manager_box"]["mgr"]
            if manager is not None:
                manager.update_patched_battle(session, result)

        replay_handles = install_replay_routes(
            app,
            enforce_limits=False,
            on_patch=_update_capture_archive,
            session_store=ReplaySessionStore(idle_ttl_seconds=LOCAL_REPLAY_SESSION_IDLE_TTL_SECONDS),
        )
        battle_sink = None
        if workspace is not None:
            from .battle_log_routes import install_battle_log_routes

            _open_battle_log(workspace)
            replay_sessions = replay_handles["sessions"]

            def battle_sink(session, facts):
                log = battle_log_box["log"]
                if log is None:
                    return
                if facts.get("refresh"):
                    # A recording may have been deleted or relinked to a corrected session.
                    log.refresh_from_session(session)
                    return
                settings = log.settings()
                if not settings["autoSave"]:
                    return
                if not settings["captureFoeName"]:
                    facts = {**facts, "foeTrainer": ""}
                log.save_session(session, facts, foe_analysis=facts.get("foeAnalysis"))

            def _refresh_battle(session):
                log = battle_log_box["log"]
                if log is not None:
                    log.refresh_from_session(session)

            replay_sessions.add_release_listener(_refresh_battle)
            install_battle_log_routes(app, get_log=lambda: battle_log_box["log"], sessions=replay_sessions)
            battle_log_box["mounted"] = True
        local_stream_handles = install_local_replay_stream_routes(
            app,
            session_store=replay_handles["sessions"],
            battle_sink=battle_sink,
        )
    app.state.replay_handles = replay_handles
    app.state.local_stream_handles = local_stream_handles

    @app.on_event("shutdown")
    async def _stop_replay_pool() -> None:
        if local_stream_handles is not None:
            local_stream_handles["stop"]()
        if replay_handles is not None:
            replay_handles["sessions"].clear()
            if replay_handles.get("pool") is not None:
                replay_handles["pool"].shutdown(wait=False, cancel_futures=True)

    # Static hosting (mounted last — API routes above resolve first): the projection data
    # layer and the built SPA. A packaged release's shared index names its immutable JS/CSS
    # through the production-scoped URL, so the local release verifier must expose that asset
    # path too even though local projection reads deliberately remain at /projection.
    # Optional so a headless/API-only bridge still runs.
    if deployment_id and dist_dir is not None and (dist_dir / "assets").is_dir():
        app.mount(
            f"/releases/{deployment_id}/dist/assets",
            StaticFiles(directory=str(dist_dir / "assets")),
            name="release-assets",
        )
    if projection_dir is not None and projection_dir.is_dir():
        app.mount("/projection", StaticFiles(directory=str(projection_dir)), name="projection")
    else:
        # No projection mounted: without this, /projection/*.json would fall through to the
        # SPA '/' mount and get index.html with a 200, so the client's fetchJson sees
        # ok=true and dies on JSON.parse('<!doctype html>') — an opaque error that hides the
        # real cause (projection was never built). A real 404 makes the failure legible.
        @app.get("/projection/{_path:path}")
        async def projection_missing(_path: str):
            raise HTTPException(404, "projection not built")

    if battle_media_dir is not None and battle_media_dir.is_dir():
        app.mount("/battle-media", StaticFiles(directory=str(battle_media_dir)), name="battle-media")

    if dist_dir is not None and dist_dir.is_dir():
        app.mount("/", _SpaStaticFiles(directory=str(dist_dir), html=True), name="spa")

    return app
