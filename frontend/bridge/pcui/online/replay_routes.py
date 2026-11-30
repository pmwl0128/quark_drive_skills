"""FastAPI route installer for the Replay Inference API (`/api/replay/v1/...`).

Supports two surfaces cleanly:
  - `require_api_key=True` (online public site): enforces External API Key auth (`Authorization:
    Bearer qdk_...` or `X-Quark-API-Key: qdk_...`), per-key rate/session/turn/LLM budgets,
    CORS headers per key, NDJSON 5s heartbeat streaming for CDN compatibility, and access logging.
  - `require_api_key=False` (local bridge debugging): skips API key requirement and exposes the
    identical endpoints for local tool development and replay verification.
"""
from __future__ import annotations

import asyncio
import functools
import hmac
import json
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from .access_log import AccessLog
from .api_keys import ApiKeyError, ApiKeyGrant, ApiKeyStore
from .limits import BudgetExhausted, OnlineLimits
from .provider import LlmProvider
from .replay_review import REPLAY_REVIEW_PESSIMISTIC_TOKENS, generate_llm_review
from ..replay.dex_runtime import get_dex_runtime
from ..replay.ncp_pool import get_ncp_pool
from ..replay.session import ReplaySession
from ..replay.session_store import ReplaySessionStore, SessionStoreError
from ..replay.showdown_adapter import parse_full_showdown_log
from ..replay.state import ReplayInputError
from ..replay.team_index import get_index_manager

REPLAY_PREFIX = "/api/replay/v1"
REPLAY_MAX_BODY = 256 * 1024
_DEFAULT_LOCAL_GRANT = ApiKeyGrant(
    key_id="local",
    label="local",
    holder="local",
    max_concurrent_sessions=16,
    rate_per_minute=0,
    daily_turn_budget=None,
    allow_llm_review=False,
    daily_llm_token_budget=None,
    total_llm_token_budget=None,
    allow_matched_teams=True,
    allowed_origins=("*",),
)


def _err(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def _extract_token(request: Request) -> str:
    auth = request.headers.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-quark-api-key", "").strip()


def _cors_headers(request: Request, allowed_origins: tuple[str, ...]) -> dict[str, str]:
    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    headers = {
        "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": "Authorization, X-Quark-API-Key, Content-Type, Accept",
        "Access-Control-Max-Age": "600",
        "Vary": "Origin, Accept-Encoding",
    }
    if "*" in allowed_origins:
        headers["Access-Control-Allow-Origin"] = "*"
    elif origin and origin in allowed_origins:
        headers["Access-Control-Allow-Origin"] = origin
    return headers


def install_replay_routes(
    app: FastAPI,
    *,
    require_api_key: bool,
    api_keys: ApiKeyStore | None = None,
    session_store: ReplaySessionStore | None = None,
    replay_pool: ThreadPoolExecutor | None = None,
    llm_pool: ThreadPoolExecutor | None = None,
    provider: LlmProvider | None = None,
    limits: OnlineLimits | None = None,
    access_log: AccessLog | None = None,
    dev_key: str | None = None,
    smoke_key: str | None = None,
    unmetered: bool = False,
    ndjson_wrapper: Callable | None = None,
    wants_ndjson: Callable[[Request], bool] | None = None,
) -> dict[str, Any]:
    """Install `/api/replay/v1/...` routes and return runtime handles for shutdown/inspection."""
    sessions = session_store or ReplaySessionStore()
    own_pool = replay_pool is None
    r_pool = replay_pool or ThreadPoolExecutor(max_workers=2, thread_name_prefix="pcui-replay")

    def _run_in(pool: ThreadPoolExecutor, fn, *args, **kwargs):
        return asyncio.get_running_loop().run_in_executor(pool, functools.partial(fn, *args, **kwargs))

    def _authenticate(request: Request) -> tuple[ApiKeyGrant, str]:
        if not require_api_key or unmetered:
            return _DEFAULT_LOCAL_GRANT, "local" if not require_api_key else "dev"
        # Allow operational smoke/dev bypass headers when explicitly provided.
        supplied_dev = request.headers.get("x-pcui-dev-key", "")
        if supplied_dev and dev_key and hmac.compare_digest(supplied_dev, dev_key):
            return ApiKeyGrant(
                key_id="dev", label="dev", holder="owner",
                max_concurrent_sessions=16, rate_per_minute=0, daily_turn_budget=None,
                allow_llm_review=True, daily_llm_token_budget=None, total_llm_token_budget=None,
                allow_matched_teams=True, allowed_origins=("*",),
            ), "dev"
        supplied_smoke = request.headers.get("x-pcui-smoke-key", "")
        if supplied_smoke and smoke_key and hmac.compare_digest(supplied_smoke, smoke_key):
            return ApiKeyGrant(
                key_id="smoke", label="smoke", holder="ops",
                max_concurrent_sessions=4, rate_per_minute=0, daily_turn_budget=None,
                allow_llm_review=False, daily_llm_token_budget=None, total_llm_token_budget=None,
                allow_matched_teams=True, allowed_origins=("*",),
            ), "smoke"
        if api_keys is None:
            raise HTTPException(503, _err("replay_api_unavailable", "API key store is not configured"))
        token = _extract_token(request)
        try:
            grant = api_keys.authenticate(token)
            api_keys.check_rate_limit(grant)
        except ApiKeyError as exc:
            raise HTTPException(exc.status, _err(exc.code, str(exc))) from exc
        # Enforce Origin allowlist when browser Origin header is present.
        origin = (request.headers.get("origin") or "").strip().rstrip("/")
        if origin and "*" not in grant.allowed_origins and origin not in grant.allowed_origins:
            raise HTTPException(403, _err("forbidden_origin", "origin not allowed for this API key"))
        return grant, "api_key"

    def _log(request: Request, access_kind: str, key_id: str | None, status: int, code: str | None, started: float) -> None:
        if access_log is None:
            return
        try:
            net = limits.ip_hash(request.client.host if request.client else "unknown")[:12] if limits else None
            access_log.record(
                access=access_kind,
                route=request.url.path,
                method=request.method,
                status=status,
                code=code,
                key_id=key_id,
                device=None,
                network=net,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        except Exception:
            traceback.print_exc()

    def _json_response(request: Request, grant: ApiKeyGrant, data: dict[str, Any], status: int = 200) -> JSONResponse:
        return JSONResponse(content=data, status_code=status, headers=_cors_headers(request, grant.allowed_origins))

    def _map_domain_error(exc: Exception) -> HTTPException:
        if isinstance(exc, json.JSONDecodeError):
            return HTTPException(400, _err("invalid_json", f"invalid JSON body: {exc.msg}"))
        if isinstance(exc, ReplayInputError):
            status = 409 if exc.code in ("revision_conflict", "session_ended") else 400
            return HTTPException(status, _err(exc.code, str(exc)))
        if isinstance(exc, SessionStoreError):
            return HTTPException(exc.status, _err(exc.code, str(exc)))
        if isinstance(exc, ApiKeyError):
            return HTTPException(exc.status, _err(exc.code, str(exc)))
        return HTTPException(500, _err("replay_internal_error", "replay deduction failed"))

    def _logged_stream(execute_coro_fn, request: Request, grant: ApiKeyGrant, access_kind: str, started: float):
        async def _wrapped(emit):
            try:
                res = await execute_coro_fn(emit)
                _log(request, access_kind, grant.key_id, 200, None, started)
                return res
            except HTTPException as exc:
                code = exc.detail.get("error", {}).get("code") if isinstance(exc.detail, dict) else None
                _log(request, access_kind, grant.key_id, exc.status_code, code, started)
                raise
            except Exception as exc:
                http_exc = _map_domain_error(exc)
                code = http_exc.detail.get("error", {}).get("code") if isinstance(http_exc.detail, dict) else None
                _log(request, access_kind, grant.key_id, http_exc.status_code, code, started)
                raise http_exc from exc

        assert ndjson_wrapper is not None
        resp = ndjson_wrapper(_wrapped, request)
        for hk, hv in _cors_headers(request, grant.allowed_origins).items():
            resp.headers[hk] = hv
        return resp

    @app.options(f"{REPLAY_PREFIX}/{{path:path}}", include_in_schema=False)
    async def replay_cors_preflight(request: Request, path: str):
        origin = (request.headers.get("origin") or "*").strip().rstrip("/")
        return Response(
            status_code=204,
            headers={
                "Access-Control-Allow-Origin": origin or "*",
                "Access-Control-Allow-Methods": "GET, POST, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Authorization, X-Quark-API-Key, Content-Type, Accept",
                "Access-Control-Max-Age": "600",
                "Vary": "Origin",
            },
        )

    @app.post(f"{REPLAY_PREFIX}/sessions")
    async def replay_start(request: Request):
        started = time.monotonic()
        access_kind, key_id = "api_key", None
        try:
            grant, access_kind = _authenticate(request)
            key_id = grant.key_id
            body = await request.json()
            if not isinstance(body, dict):
                raise ReplayInputError("request body must be a JSON object")
            opts = dict(body.get("options") or {})
            if not grant.allow_matched_teams:
                opts["includeMatchedTeams"] = False
            body = {**body, "options": opts}

            def _work() -> dict[str, Any]:
                sess = ReplaySession(
                    start_request=body,
                    dex=get_dex_runtime(),
                    ncp=get_ncp_pool(),
                    index_mgr=get_index_manager(),
                )
                expires_at = sessions.put(grant.key_id, sess, owner_cap=grant.max_concurrent_sessions)
                return sess.initial_response(expires_at=expires_at)

            result = await _run_in(r_pool, _work)
            _log(request, access_kind, key_id, 200, None, started)
            return _json_response(request, grant, result)
        except HTTPException as exc:
            code = exc.detail.get("error", {}).get("code") if isinstance(exc.detail, dict) else None
            _log(request, access_kind, key_id, exc.status_code, code, started)
            raise
        except Exception as exc:
            http_exc = _map_domain_error(exc)
            code = http_exc.detail.get("error", {}).get("code") if isinstance(http_exc.detail, dict) else None
            _log(request, access_kind, key_id, http_exc.status_code, code, started)
            raise http_exc from exc

    @app.post(f"{REPLAY_PREFIX}/sessions/import")
    async def replay_import(request: Request):
        started = time.monotonic()
        access_kind, key_id = "api_key", None
        try:
            grant, access_kind = _authenticate(request)
            key_id = grant.key_id
            body = await request.json()
            if not isinstance(body, dict) or not isinstance(body.get("snapshot"), dict):
                raise ReplayInputError("snapshot object is required", field_path="snapshot")
            mode = body.get("mode", "restore_session")
            if mode not in ("restore_session", "batch_timeline"):
                raise ReplayInputError("mode must be 'restore_session' or 'batch_timeline'", field_path="mode")
            snapshot = body["snapshot"]
            turns_count = max(1, len(snapshot.get("turns") or []))
            if require_api_key and not unmetered and api_keys is not None and access_kind == "api_key":
                api_keys.consume_turn(grant, cost=turns_count)

            overrides = {
                k: body[k] for k in ("detailLevel", "matchupScope", "includeMatchedTeams", "matchedTeamsLimit", "localize")
                if k in body
            }
            if not grant.allow_matched_teams:
                overrides["includeMatchedTeams"] = False

            async def _execute(_emit=None) -> dict[str, Any]:
                def _work() -> dict[str, Any]:
                    sess, latest, timeline, warns = ReplaySession.from_snapshot(
                        snapshot,
                        overrides=overrides,
                        collect_timeline=(mode == "batch_timeline"),
                        dex=get_dex_runtime(),
                        ncp=get_ncp_pool(),
                        index_mgr=get_index_manager(),
                    )
                    sess_meta = None
                    if mode == "restore_session":
                        exp = sessions.put(grant.key_id, sess, owner_cap=grant.max_concurrent_sessions)
                        latest["session"]["expiresAt"] = exp
                        sess_meta = latest["session"]
                    out: dict[str, Any] = {
                        "schema": "quark_drive_replay_import.v1",
                        "mode": mode,
                        "session": sess_meta,
                        "environment": sess.environment_watermark(),
                        "latest": latest,
                        "integritySummary": sess.integrity_summary(),
                        "warnings": warns,
                    }
                    if timeline is not None:
                        out["timeline"] = timeline
                    return out

                return await _run_in(r_pool, _work)

            if ndjson_wrapper is not None and wants_ndjson is not None and wants_ndjson(request):
                return _logged_stream(_execute, request, grant, access_kind, started)

            result = await _execute()
            _log(request, access_kind, key_id, 200, None, started)
            return _json_response(request, grant, result)
        except HTTPException as exc:
            code = exc.detail.get("error", {}).get("code") if isinstance(exc.detail, dict) else None
            _log(request, access_kind, key_id, exc.status_code, code, started)
            raise
        except Exception as exc:
            http_exc = _map_domain_error(exc)
            code = http_exc.detail.get("error", {}).get("code") if isinstance(http_exc.detail, dict) else None
            _log(request, access_kind, key_id, http_exc.status_code, code, started)
            raise http_exc from exc

    @app.post(f"{REPLAY_PREFIX}/sessions/from-showdown-log")
    async def replay_from_showdown_log(request: Request):
        started = time.monotonic()
        access_kind, key_id = "api_key", None
        try:
            grant, access_kind = _authenticate(request)
            key_id = grant.key_id
            body = await request.json()
            if not isinstance(body, dict):
                raise ReplayInputError("request body must be a JSON object")
            raw_log = body.get("log")
            mine_team = body.get("mineTeam")
            if raw_log is None or not isinstance(mine_team, list) or not mine_team:
                raise ReplayInputError("log and non-empty mineTeam are required", field_path="log")
            perspective = body.get("perspective", "p1")
            if perspective not in ("p1", "p2"):
                raise ReplayInputError("perspective must be 'p1' or 'p2'", field_path="perspective")
            mode = body.get("mode", "restore_session")
            if mode not in ("restore_session", "batch_timeline"):
                raise ReplayInputError("mode must be 'restore_session' or 'batch_timeline'", field_path="mode")

            opts = dict(body.get("options") or {})
            overrides = {
                k: body[k] for k in ("detailLevel", "matchupScope", "includeMatchedTeams", "matchedTeamsLimit", "localize")
                if k in body
            }
            if not grant.allow_matched_teams:
                opts["includeMatchedTeams"] = False
                overrides["includeMatchedTeams"] = False

            parsed = parse_full_showdown_log(
                raw_log,
                mine_team=mine_team,
                perspective=perspective,
                options=opts or None,
            )
            if not parsed["start"].get("foePreview"):
                raise ReplayInputError("could not detect any opponent Pokemon in Showdown log", field_path="log")

            turns_count = max(1, len(parsed["turns"]))
            if require_api_key and not unmetered and api_keys is not None and access_kind == "api_key":
                api_keys.consume_turn(grant, cost=turns_count)

            snapshot = {
                "schema": "quark_drive_replay_snapshot.v1",
                "start": parsed["start"],
                "turns": parsed["turns"],
            }

            async def _execute(_emit=None) -> dict[str, Any]:
                def _work() -> dict[str, Any]:
                    sess, latest, timeline, warns = ReplaySession.from_snapshot(
                        snapshot,
                        overrides=overrides,
                        collect_timeline=(mode == "batch_timeline"),
                        dex=get_dex_runtime(),
                        ncp=get_ncp_pool(),
                        index_mgr=get_index_manager(),
                    )
                    sess_meta = None
                    if mode == "restore_session":
                        exp = sessions.put(grant.key_id, sess, owner_cap=grant.max_concurrent_sessions)
                        latest["session"]["expiresAt"] = exp
                        sess_meta = latest["session"]
                    out: dict[str, Any] = {
                        "schema": "quark_drive_replay_import.v1",
                        "mode": mode,
                        "session": sess_meta,
                        "environment": sess.environment_watermark(),
                        "latest": latest,
                        "detectedWinner": parsed["winner"],
                        "integritySummary": sess.integrity_summary(),
                        "warnings": [*parsed["warnings"], *warns],
                    }
                    if timeline is not None:
                        out["timeline"] = timeline
                    return out

                return await _run_in(r_pool, _work)

            if ndjson_wrapper is not None and wants_ndjson is not None and wants_ndjson(request):
                return _logged_stream(_execute, request, grant, access_kind, started)

            result = await _execute()
            _log(request, access_kind, key_id, 200, None, started)
            return _json_response(request, grant, result)
        except HTTPException as exc:
            code = exc.detail.get("error", {}).get("code") if isinstance(exc.detail, dict) else None
            _log(request, access_kind, key_id, exc.status_code, code, started)
            raise
        except Exception as exc:
            http_exc = _map_domain_error(exc)
            code = http_exc.detail.get("error", {}).get("code") if isinstance(http_exc.detail, dict) else None
            _log(request, access_kind, key_id, http_exc.status_code, code, started)
            raise http_exc from exc

    @app.post(f"{REPLAY_PREFIX}/sessions/{{session_id}}/simulate")
    async def replay_simulate(session_id: str, request: Request):
        started = time.monotonic()
        access_kind, key_id = "api_key", None
        try:
            grant, access_kind = _authenticate(request)
            key_id = grant.key_id
            body = await request.json()
            if not isinstance(body, dict):
                raise ReplayInputError("request body must be a JSON object")
            step_cost = max(1, len(body.get("steps") or [1]))
            if require_api_key and not unmetered and api_keys is not None and access_kind == "api_key":
                api_keys.consume_turn(grant, cost=step_cost)

            async def _execute(_emit=None) -> dict[str, Any]:
                sess, _ = sessions.acquire(grant.key_id, session_id)
                try:
                    return await _run_in(r_pool, sess.simulate, body)
                finally:
                    sessions.release(session_id)

            if ndjson_wrapper is not None and wants_ndjson is not None and wants_ndjson(request):
                return _logged_stream(_execute, request, grant, access_kind, started)

            result = await _execute()
            _log(request, access_kind, key_id, 200, None, started)
            return _json_response(request, grant, result)
        except HTTPException as exc:
            code = exc.detail.get("error", {}).get("code") if isinstance(exc.detail, dict) else None
            _log(request, access_kind, key_id, exc.status_code, code, started)
            raise
        except Exception as exc:
            http_exc = _map_domain_error(exc)
            code = http_exc.detail.get("error", {}).get("code") if isinstance(http_exc.detail, dict) else None
            _log(request, access_kind, key_id, http_exc.status_code, code, started)
            raise http_exc from exc

    @app.post(f"{REPLAY_PREFIX}/sessions/{{session_id}}/turn")
    async def replay_turn(session_id: str, request: Request):
        started = time.monotonic()
        access_kind, key_id = "api_key", None
        try:
            grant, access_kind = _authenticate(request)
            key_id = grant.key_id
            body = await request.json()
            if not isinstance(body, dict):
                raise ReplayInputError("request body must be a JSON object")
            if not grant.allow_matched_teams:
                body = {**body, "includeMatchedTeams": False}

            async def _execute(_emit=None) -> dict[str, Any]:
                sess, expires_at = sessions.acquire(grant.key_id, session_id)
                try:
                    prev_rev = sess.revision
                    result = await _run_in(r_pool, sess.step_turn, body, expires_at=expires_at)
                    # Only charge turn quota when revision actually advanced (not on idempotent retry).
                    if sess.revision > prev_rev and require_api_key and not unmetered and api_keys is not None and access_kind == "api_key":
                        api_keys.consume_turn(grant, cost=1)
                    return result
                finally:
                    sessions.release(session_id)

            if ndjson_wrapper is not None and wants_ndjson is not None and wants_ndjson(request):
                return _logged_stream(_execute, request, grant, access_kind, started)

            result = await _execute()
            _log(request, access_kind, key_id, 200, None, started)
            return _json_response(request, grant, result)
        except HTTPException as exc:
            code = exc.detail.get("error", {}).get("code") if isinstance(exc.detail, dict) else None
            _log(request, access_kind, key_id, exc.status_code, code, started)
            raise
        except Exception as exc:
            http_exc = _map_domain_error(exc)
            code = http_exc.detail.get("error", {}).get("code") if isinstance(http_exc.detail, dict) else None
            _log(request, access_kind, key_id, http_exc.status_code, code, started)
            raise http_exc from exc

    @app.get(f"{REPLAY_PREFIX}/sessions/{{session_id}}/state")
    async def replay_state(
        session_id: str,
        request: Request,
        detailLevel: str | None = None,
        matchupScope: str | None = None,
        topKSets: int | None = None,
        includeMatchedTeams: bool | None = None,
        matchedTeamsLimit: int | None = None,
        localize: str | None = None,
    ):
        started = time.monotonic()
        access_kind, key_id = "api_key", None
        try:
            grant, access_kind = _authenticate(request)
            key_id = grant.key_id
            overrides = {
                "detailLevel": detailLevel,
                "matchupScope": matchupScope,
                "topKSets": topKSets,
                "includeMatchedTeams": False if not grant.allow_matched_teams else includeMatchedTeams,
                "matchedTeamsLimit": matchedTeamsLimit,
                "localize": localize,
            }
            sess, expires_at = sessions.acquire(grant.key_id, session_id)
            try:
                result = await _run_in(r_pool, sess.query_state, overrides, expires_at=expires_at)
            finally:
                sessions.release(session_id)
            _log(request, access_kind, key_id, 200, None, started)
            return _json_response(request, grant, result)
        except HTTPException as exc:
            code = exc.detail.get("error", {}).get("code") if isinstance(exc.detail, dict) else None
            _log(request, access_kind, key_id, exc.status_code, code, started)
            raise
        except Exception as exc:
            http_exc = _map_domain_error(exc)
            code = http_exc.detail.get("error", {}).get("code") if isinstance(http_exc.detail, dict) else None
            _log(request, access_kind, key_id, http_exc.status_code, code, started)
            raise http_exc from exc

    @app.get(f"{REPLAY_PREFIX}/sessions/{{session_id}}/export")
    async def replay_export(session_id: str, request: Request):
        started = time.monotonic()
        access_kind, key_id = "api_key", None
        try:
            grant, access_kind = _authenticate(request)
            key_id = grant.key_id
            sess, _ = sessions.acquire(grant.key_id, session_id)
            try:
                snap = sess.export_snapshot()
            finally:
                sessions.release(session_id)
            _log(request, access_kind, key_id, 200, None, started)
            return _json_response(request, grant, snap)
        except HTTPException as exc:
            code = exc.detail.get("error", {}).get("code") if isinstance(exc.detail, dict) else None
            _log(request, access_kind, key_id, exc.status_code, code, started)
            raise
        except Exception as exc:
            http_exc = _map_domain_error(exc)
            code = http_exc.detail.get("error", {}).get("code") if isinstance(http_exc.detail, dict) else None
            _log(request, access_kind, key_id, http_exc.status_code, code, started)
            raise http_exc from exc

    @app.post(f"{REPLAY_PREFIX}/sessions/{{session_id}}/end")
    async def replay_end(session_id: str, request: Request):
        started = time.monotonic()
        access_kind, key_id = "api_key", None
        try:
            grant, access_kind = _authenticate(request)
            key_id = grant.key_id
            raw = await request.body()
            body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
            if not isinstance(body, dict):
                raise ReplayInputError("request body must be a JSON object")

            async def _execute(_emit=None) -> dict[str, Any]:
                sess, _ = sessions.acquire(grant.key_id, session_id)
                removed = False
                try:
                    exp_rev = body.get("expectedRevision")
                    if exp_rev is not None and exp_rev != sess.revision:
                        raise ReplayInputError(
                            f"revision conflict: expected {exp_rev}, current is {sess.revision}",
                            code="revision_conflict",
                            field_path="expectedRevision",
                        )
                    summary = await _run_in(
                        r_pool,
                        sess.finish,
                        winner=str(body.get("winner") or "unknown"),
                        reason=body.get("reason"),
                        detail_level=body.get("detailLevel"),
                        localize=body.get("localize"),
                    )
                    if not grant.allow_matched_teams:
                        summary["teamPriors"]["matchedTeams"] = []
                        summary["teamPriors"]["matchedTeamsIncluded"] = False

                    if body.get("includeLlmReview"):
                        if provider is None:
                            summary["llmReview"] = {
                                "status": "degraded", "content": None,
                                "errorCode": "llm_unavailable", "model": None,
                            }
                        else:
                            key_res = None
                            budget_day = None
                            try:
                                if require_api_key and not unmetered and api_keys is not None and access_kind == "api_key":
                                    key_res = api_keys.reserve_llm(grant, REPLAY_REVIEW_PESSIMISTIC_TOKENS, request.url.path)
                                if limits is not None and not unmetered and access_kind == "api_key":
                                    budget_day = limits.reserve_budget(REPLAY_REVIEW_PESSIMISTIC_TOKENS)
                            except (ApiKeyError, BudgetExhausted) as bexc:
                                err_code = bexc.code if isinstance(bexc, ApiKeyError) else "budget_exhausted"
                                summary["llmReview"] = {
                                    "status": "degraded", "content": None,
                                    "errorCode": err_code, "model": None,
                                }
                            else:
                                spent = 0
                                try:
                                    target_pool = llm_pool or r_pool
                                    lang = str(body.get("localize") or sess.default_options.get("localize") or "zh")
                                    review_dto, spent = await _run_in(
                                        target_pool, generate_llm_review, provider, summary, lang=lang,
                                    )
                                    summary["llmReview"] = review_dto
                                finally:
                                    if key_res is not None and api_keys is not None:
                                        api_keys.settle_llm(key_res, spent)
                                    if limits is not None:
                                        if budget_day is not None:
                                            limits.settle_budget(spent, budget_day, REPLAY_REVIEW_PESSIMISTIC_TOKENS)
                                        elif spent > 0:
                                            limits.record_spent(spent)

                    sessions.release(session_id, remove=True)
                    removed = True
                    return summary
                finally:
                    if not removed:
                        sessions.release(session_id)

            if ndjson_wrapper is not None and wants_ndjson is not None and wants_ndjson(request):
                return _logged_stream(_execute, request, grant, access_kind, started)

            result = await _execute()
            _log(request, access_kind, key_id, 200, None, started)
            return _json_response(request, grant, result)
        except HTTPException as exc:
            code = exc.detail.get("error", {}).get("code") if isinstance(exc.detail, dict) else None
            _log(request, access_kind, key_id, exc.status_code, code, started)
            raise
        except Exception as exc:
            http_exc = _map_domain_error(exc)
            code = http_exc.detail.get("error", {}).get("code") if isinstance(http_exc.detail, dict) else None
            _log(request, access_kind, key_id, http_exc.status_code, code, started)
            raise http_exc from exc

    @app.delete(f"{REPLAY_PREFIX}/sessions/{{session_id}}")
    async def replay_delete(session_id: str, request: Request):
        started = time.monotonic()
        access_kind, key_id = "api_key", None
        try:
            grant, access_kind = _authenticate(request)
            key_id = grant.key_id
            deleted = sessions.delete(grant.key_id, session_id)
            if not deleted:
                raise SessionStoreError("session_not_found", "replay session not found", status=404)
            _log(request, access_kind, key_id, 200, None, started)
            return _json_response(request, grant, {"ok": True, "sessionId": session_id})
        except HTTPException as exc:
            code = exc.detail.get("error", {}).get("code") if isinstance(exc.detail, dict) else None
            _log(request, access_kind, key_id, exc.status_code, code, started)
            raise
        except Exception as exc:
            http_exc = _map_domain_error(exc)
            code = http_exc.detail.get("error", {}).get("code") if isinstance(http_exc.detail, dict) else None
            _log(request, access_kind, key_id, http_exc.status_code, code, started)
            raise http_exc from exc

    return {
        "sessions": sessions,
        "pool": r_pool if own_pool else None,
    }
