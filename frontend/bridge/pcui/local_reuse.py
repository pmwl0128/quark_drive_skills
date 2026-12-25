"""Safe local `pcui serve` CLI reuse with strict identity, authorization, and inline-only checks.

Design contract (frontend/design.md §4.1):
- Local CLI callers may reuse a running `pcui serve` daemon for bounded read-only operators ONLY
  after verifying protocol version, workspace identity (strict symmetry with server workspace),
  data identity (`season`, `rule`, `sourceFingerprints`), calc engine digest, and local
  `X-PCUI-Secret` authorization over loopback.
- Only whitelisted deterministic read-only operators with deny-by-default per-op parameter
  allowlists and bounded inline JSON payloads (<= 256 KiB, zero arbitrary file paths, zero raw
  argv passthrough, zero `op` key override) are accepted.
- Unreachable daemon, disabled env flag (`PCUI_DISABLE_LOCAL_REUSE=1`), non-loopback host,
  unauthorized secret, or any identity mismatch cleanly returns `None` so the caller transparently
  falls back to offline execution without error.
"""
from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .capabilities import WEB_PROTOCOL_VERSION, calc_engine_digest, source_fingerprints
from .paths import META_DATA, SKILLS_ROOT
from .security import Security, pid_alive, read_daemon_file

_DEX_DIGEST_CACHE: dict[str, tuple[int, int, str]] = {}


def dex_data_digest(skills_root: Path | None = None) -> str:
    """Fast cached SHA-256[:16] of `champions_dex.sqlite` so local reuse never crosses dex builds."""
    root = (skills_root or SKILLS_ROOT).resolve()
    db_path = root / "pokemon-champions-dex" / "data" / "champions_dex.sqlite"
    st = db_path.stat()
    key = str(db_path)
    cached = _DEX_DIGEST_CACHE.get(key)
    if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    digest = hashlib.sha256(db_path.read_bytes()).hexdigest()[:16]
    _DEX_DIGEST_CACHE[key] = (st.st_mtime_ns, st.st_size, digest)
    return digest

LOCAL_CLI_OP_MAX_BYTES = 256 * 1024

# Strict deny-by-default per-operator parameter allowlist matching `_dispatch_session_op` in
# `team.py` for deterministic, read-only operators ONLY. `schema`, `code`, `team-code`,
# `code-status`, `image-ocr`, `bring-sheet`, `lead-probe`, `parse`, `search`, `show`, and
# `landscape` (disk cache writes) are intentionally excluded from this surface.
LOCAL_CLI_OP_ALLOWED_PARAMS: dict[str, frozenset[str]] = {
    "validate": frozenset({"file", "context", "view"}),
    "diagnose": frozenset({"file", "context", "aspect", "with_check", "top_k", "focus", "view", "summary_limit"}),
    "rules-facts": frozenset(),
    "type-matchup": frozenset({"attack_type", "pokemon", "types", "ability"}),
    "frame": frozenset({"game_format", "format", "season", "context", "species", "draw", "seed", "seen_teams", "view"}),
    "observed": frozenset({"game_format", "format", "season", "context", "species", "limit", "order", "seed", "seen_teams"}),
    "field-buckets": frozenset({"game_format", "format", "season", "limit"}),
    "topmeta": frozenset({"game_format", "format", "scope", "species", "view", "summary_limit"}),
    "oppmatrix": frozenset({"species", "game_format", "format", "season", "vs", "as_checks", "all", "view", "summary_limit"}),
    "repset": frozenset({"species", "game_format", "format", "season", "max_clusters", "view"}),
    "counters": frozenset({"species", "game_format", "format", "top_n", "view", "summary_limit"}),
    "ko-scan": frozenset({"species", "game_format", "format", "top_n", "direction", "view", "summary_limit"}),
    "speed-ladder": frozenset({"species", "game_format", "format", "set", "conditions", "limit", "opponent_ranges", "view", "summary_limit"}),
    "matchup": frozenset({"file", "context", "top_k", "as_checks", "view", "summary_limit", "opponents", "conditions", "field_pool", "with_selection", "selection_filters"}),
    "select": frozenset({"file", "context", "with_check", "top_k", "opponents", "conditions", "field_pool", "filters", "require_no_c0", "must_cover", "require_member", "active_mega", "view", "summary_limit"}),
    "review": frozenset({"file", "context", "top_k", "focus", "opponents", "conditions", "view", "summary_limit", "fail_on_verdict"}),
    "try": frozenset({"file", "context", "top_k", "focus", "opponents", "conditions", "changes", "view", "summary_limit", "fail_on_verdict"}),
    "slate-evaluate": frozenset({"file", "top_k", "frame_output", "view", "fail_on_verdict"}),
    "fill": frozenset({"file", "context", "slot"}),
    "replace": frozenset({"file", "context", "with_check", "top_k"}),
    "tune": frozenset({"file", "context", "from_cell", "frontier", "top_k", "opponents", "conditions", "field_pool", "view"}),
    "scenario": frozenset({"file"}),
    "threshold": frozenset({"file"}),
    "vocab": frozenset(),
}

LOCAL_CLI_OP_WHITELIST = frozenset(LOCAL_CLI_OP_ALLOWED_PARAMS)
LOCAL_CLI_SESSION_MAX_OPS = 32

_LOCAL_CLI_GROUP_ALIASES: dict[str, str] = {
    "ground frame": "frame",
    "ground repset": "repset",
    "ground observed": "observed",
    "ground counters": "counters",
    "ground ko-scan": "ko-scan",
    "ground oppmatrix": "oppmatrix",
    "inspect validate": "validate",
    "inspect diagnose": "diagnose",
    "inspect review": "review",
    "inspect try": "try",
    "inspect slate-evaluate": "slate-evaluate",
    "inspect fill": "fill",
    "inspect replace": "replace",
    "inspect type-matchup": "type-matchup",
    "inspect rules-facts": "rules-facts",
    "sim matchup": "matchup",
    "sim select": "select",
    "sim scenario": "scenario",
    "sim threshold": "threshold",
    "tune speed-ladder": "speed-ladder",
    "library topmeta": "topmeta",
    "library field-buckets": "field-buckets",
}


def normalize_cli_op_name(raw_op: Any) -> str | None:
    if not isinstance(raw_op, str):
        return None
    cleaned = " ".join(raw_op.strip().lower().split())
    if cleaned in _LOCAL_CLI_GROUP_ALIASES:
        return _LOCAL_CLI_GROUP_ALIASES[cleaned]
    return cleaned.replace("_", "-")

# Any field that `team.py` could interpret as a filesystem path MUST be inline JSON (dict/list)
# or rejected outright.
LOCAL_CLI_OP_FILE_FIELDS = frozenset({
    "file",
    "context",
    "frame_output",
    "seen_teams",
    "set",
    "conditions",
    "changes",
    "focus",
    "opponents",
    "field_pool",
    "notes",
    "team",
    "images",
    "image2",
    "file_a",
    "file_b",
    "team_file",
    "spec_file",
    "image",
})

LOCAL_CLI_OP_FORBIDDEN_PARAMS = frozenset({"op", "argv", "out", "spec", "session"})

_TRUTHY = frozenset({"1", "true", "yes", "on"})


class LocalReuseError(RuntimeError):
    """Raised only when `allow_fallback=False` and local daemon reuse is rejected."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def local_reuse_disabled() -> bool:
    return os.environ.get("PCUI_DISABLE_LOCAL_REUSE", "").strip().lower() in _TRUTHY


def _format_http_authority(host: str, port: int) -> str:
    clean = host.strip()
    if ":" in clean and not clean.startswith("["):
        return f"[{clean}]:{port}"
    return f"{clean}:{port}"


def resolve_local_workspace_id() -> str | None:
    """Resolve the caller's local configured workspace identity (SHA-256[:24] of normcase path),
    matching `Workspace.identity` without opening or locking `sessions.db`."""
    try:
        from .config import load_runtime_config
        from .workspace import default_workspace, workspace_path

        cfg = load_runtime_config()
        if cfg.workspace_dir:
            ws_path = workspace_path(cfg.workspace_dir)
            if not ws_path.is_dir():
                return None
        else:
            cand = default_workspace().expanduser().resolve()
            if not (cand / ".bridge.lock").exists():
                return None
            ws_path = cand
        return hashlib.sha256(os.path.normcase(str(ws_path)).encode()).hexdigest()[:24]
    except Exception:
        return None


def local_identity(
    *,
    workspace_id: str | None = None,
    deployment_id: str | None = None,
    source_fingerprints_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute the local CLI's complete identity tuple (protocol + data + calc + optional workspace)."""
    current = json.loads((META_DATA / "current.json").read_text(encoding="utf-8"))
    cur = current["current"]
    season = str(cur["season"])
    rule = str(cur["rule"])
    sf = (
        dict(source_fingerprints_override)
        if source_fingerprints_override is not None
        else source_fingerprints(season, rule)
    )
    ident: dict[str, Any] = {
        "webProtocolVersion": WEB_PROTOCOL_VERSION,
        "season": season,
        "rule": rule,
        "calcEngineDigest": calc_engine_digest(),
        "sourceFingerprints": sf,
        "dexDataDigest": dex_data_digest(),
    }
    if workspace_id is not None:
        ident["workspaceId"] = workspace_id
    if deployment_id is not None:
        ident["deploymentId"] = deployment_id
    return ident


def verify_server_identity(
    expected: dict[str, Any],
    caps: dict[str, Any],
    *,
    server_workspace_id: str | None = None,
    server_dex_digest: str | None = None,
) -> list[str]:
    """Return a list of mismatched identity fields (empty list == exact match).

    Fail-closed on every required dimension:
    - protocol version (`webProtocolVersion`)
    - environment (`season`, `rule`)
    - calculation authority (`calcEngineDigest`)
    - per-format data fingerprints (`sourceFingerprints`, mandatory non-empty dict)
    - dex database digest (`dexDataDigest` when server supplies `server_dex_digest`)
    - symmetric workspace identity (`workspaceId` MUST match `server_workspace_id`, including
      requiring callers to supply matching `workspaceId` whenever the server has a workspace)
    - optional `deploymentId` when supplied by caller
    """
    mismatches: list[str] = []
    if not isinstance(expected, dict) or not isinstance(caps, dict):
        return ["invalid_identity_payload"]
    env = caps.get("environment") if isinstance(caps.get("environment"), dict) else {}

    required_pairs = (
        ("webProtocolVersion", expected.get("webProtocolVersion"), caps.get("webProtocolVersion")),
        ("season", expected.get("season"), env.get("season")),
        ("rule", expected.get("rule"), env.get("rule")),
        ("calcEngineDigest", expected.get("calcEngineDigest"), env.get("calcEngineDigest")),
    )
    for key, want, actual in required_pairs:
        if not isinstance(want, str) or not want or want != actual:
            mismatches.append(key)

    want_sf = expected.get("sourceFingerprints")
    actual_sf = env.get("sourceFingerprints")
    if not isinstance(want_sf, dict) or not want_sf or want_sf != actual_sf:
        mismatches.append("sourceFingerprints")

    if server_dex_digest is not None:
        want_dex = expected.get("dexDataDigest")
        if not isinstance(want_dex, str) or not want_dex or want_dex != server_dex_digest:
            mismatches.append("dexDataDigest")

    if "deploymentId" in expected and expected["deploymentId"] is not None:
        if expected["deploymentId"] != caps.get("deploymentId"):
            mismatches.append("deploymentId")

    want_ws = expected.get("workspaceId")
    if server_workspace_id is not None:
        if not isinstance(want_ws, str) or want_ws != server_workspace_id:
            mismatches.append("workspaceId")
    elif want_ws is not None:
        mismatches.append("workspaceId")

    return mismatches


def _contains_json_ref(value: Any) -> bool:
    """Reject `$ref` pointers inside file-bearing fields so a pointer cannot resolve to a disk path."""
    if isinstance(value, dict):
        if "$ref" in value:
            return True
        return any(_contains_json_ref(v) for v in value.values())
    if isinstance(value, list):
        return any(_contains_json_ref(item) for item in value)
    return False


def _validate_identity_block(identity: Any) -> dict[str, Any]:
    if not isinstance(identity, dict):
        raise LocalReuseError(400, "missing_identity", "identity object is required")
    for req_key in ("webProtocolVersion", "season", "rule", "calcEngineDigest", "dexDataDigest"):
        val = identity.get(req_key)
        if not isinstance(val, str) or not val.strip():
            raise LocalReuseError(400, "missing_identity", f"identity.{req_key} is required")
    sf = identity.get("sourceFingerprints")
    if not isinstance(sf, dict) or not sf:
        raise LocalReuseError(400, "missing_identity", "identity.sourceFingerprints is required")
    return dict(identity)


def _validate_op_and_params(raw_op: Any, params: Any) -> tuple[str, dict[str, Any]]:
    norm_op = normalize_cli_op_name(raw_op)
    if not isinstance(raw_op, str) or norm_op is None or norm_op not in LOCAL_CLI_OP_WHITELIST:
        raise LocalReuseError(400, "op_not_allowed", f"operator {raw_op!r} is not allowed on /api/local/cli-op")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise LocalReuseError(400, "bad_input", "params must be a JSON object")

    allowed_keys = LOCAL_CLI_OP_ALLOWED_PARAMS[norm_op]
    for key in params:
        if key in LOCAL_CLI_OP_FORBIDDEN_PARAMS:
            raise LocalReuseError(400, "disallowed_param", f"parameter {key!r} is forbidden")
        if key not in allowed_keys:
            raise LocalReuseError(
                400,
                "disallowed_param",
                f"parameter {key!r} is not allowed for operator {norm_op!r}",
            )

    for field in LOCAL_CLI_OP_FILE_FIELDS:
        if field not in params or params[field] is None:
            continue
        if not isinstance(params[field], (dict, list)) or _contains_json_ref(params[field]):
            raise LocalReuseError(
                400,
                "inline_json_required",
                f"params.{field} must be inline JSON (object or array without $ref), not a filesystem path",
            )
    return norm_op, dict(params)


def validate_cli_op_request(body: Any) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """Validate `/api/local/cli-op` single-op body structure, operator whitelist, deny-by-default params,
    and inline-only file fields.

    Returns `(op, params, identity)` or raises `LocalReuseError(400, code, message)`.
    """
    if not isinstance(body, dict):
        raise LocalReuseError(400, "bad_input", "request body must be a JSON object")
    if "argv" in body:
        raise LocalReuseError(400, "raw_argv_forbidden", "raw argv passthrough is not allowed")
    if "ops" in body:
        raise LocalReuseError(400, "bad_input", "single-op request cannot include 'ops'")

    identity = _validate_identity_block(body.get("identity"))
    op, params = _validate_op_and_params(body.get("op"), body.get("params"))
    return op, params, identity


def validate_cli_session_request(body: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Validate `/api/local/cli-op` multi-op session batch (`{"ops": [...], "identity": ...}`).

    Returns `(clean_steps, identity)` where each step has normalized `op` placed last.
    """
    if not isinstance(body, dict):
        raise LocalReuseError(400, "bad_input", "request body must be a JSON object")
    if "argv" in body:
        raise LocalReuseError(400, "raw_argv_forbidden", "raw argv passthrough is not allowed")
    if "op" in body or "params" in body:
        raise LocalReuseError(400, "bad_input", "batch session request cannot mix 'ops' with 'op'/'params'")

    identity = _validate_identity_block(body.get("identity"))
    raw_ops = body.get("ops")
    if not isinstance(raw_ops, list) or not raw_ops:
        raise LocalReuseError(400, "bad_input", "ops must be a non-empty JSON array")
    if len(raw_ops) > LOCAL_CLI_SESSION_MAX_OPS:
        raise LocalReuseError(
            400,
            "too_many_ops",
            f"ops exceeds maximum batch size of {LOCAL_CLI_SESSION_MAX_OPS}",
        )
    clean_steps: list[dict[str, Any]] = []
    for step in raw_ops:
        if not isinstance(step, dict):
            raise LocalReuseError(400, "bad_input", "each step in ops must be a JSON object")
        raw_step_op = step.get("op")
        step_params = {k: v for k, v in step.items() if k != "op"}
        norm_op, valid_params = _validate_op_and_params(raw_step_op, step_params)
        # Reject `$ref` anywhere in batch steps so local reuse remains 100% self-contained inline JSON.
        if _contains_json_ref(valid_params):
            raise LocalReuseError(400, "inline_json_required", "$ref pointers are not supported on /api/local/cli-op")
        clean_steps.append({**valid_params, "op": norm_op})
    return clean_steps, identity


def _default_http_requester(
    method: str,
    url: str,
    headers: dict[str, str],
    body_bytes: bytes | None,
    timeout: float,
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        try:
            data = exc.read()
        except Exception:
            data = b""
        return int(exc.code), data


def _execute_local_reuse_http(
    build_payload: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    expected_identity: dict[str, Any] | None,
    daemon_info: dict[str, Any] | None,
    timeout: float,
    probe_timeout: float,
    http_requester: Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, bytes]] | None,
    allow_fallback: bool,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Shared loopback daemon probe, symmetric identity verification, and POST `/api/local/cli-op`."""
    info = daemon_info if daemon_info is not None else read_daemon_file()
    if not isinstance(info, dict):
        return None
    port = info.get("port")
    secret = info.get("secret")
    if not isinstance(port, int) or port <= 0 or not isinstance(secret, str) or not secret:
        return None
    if daemon_info is None:
        pid = info.get("pid")
        if not isinstance(pid, int) or not pid_alive(pid):
            return None

    host = str(info.get("host") or "127.0.0.1").strip()
    authority = _format_http_authority(host, port)
    if not Security.host_allowed(authority):
        if not allow_fallback:
            raise LocalReuseError(403, "non_loopback_host", f"refusing to send local secret to non-loopback host {host!r}")
        return None

    try:
        ident = dict(expected_identity) if expected_identity is not None else local_identity()
    except Exception as exc:
        if not allow_fallback:
            raise LocalReuseError(500, "identity_unavailable", f"cannot compute local identity: {exc}") from exc
        return None

    prelim_payload = build_payload(ident)
    prelim_bytes = json.dumps(prelim_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(prelim_bytes) > LOCAL_CLI_OP_MAX_BYTES:
        if not allow_fallback:
            raise LocalReuseError(413, "body_too_large", "inline payload exceeds 256 KiB limit")
        return None

    base_url = f"http://{authority}"
    requester = http_requester or _default_http_requester
    base_headers = {
        "Host": authority,
        "X-PCUI-Secret": secret,
    }

    # Step 1: Probe `/api/capabilities` and `/api/workspace` before shipping the operator payload.
    try:
        status, raw = requester("GET", f"{base_url}/api/capabilities", dict(base_headers), None, probe_timeout)
    except Exception:
        return None
    if status != 200:
        if not allow_fallback:
            raise LocalReuseError(status, "capabilities_unavailable", f"/api/capabilities returned HTTP {status}")
        return None
    try:
        caps = json.loads(raw.decode("utf-8"))
    except Exception:
        return None

    server_ws_id: str | None = None
    try:
        ws_status, ws_raw = requester("GET", f"{base_url}/api/workspace", dict(base_headers), None, probe_timeout)
        if ws_status == 200:
            ws_doc = json.loads(ws_raw.decode("utf-8"))
            if isinstance(ws_doc, dict) and isinstance(ws_doc.get("workspaceId"), str):
                server_ws_id = ws_doc["workspaceId"]
    except Exception:
        server_ws_id = None

    if expected_identity is None and server_ws_id is not None and "workspaceId" not in ident:
        local_ws_id = resolve_local_workspace_id()
        if local_ws_id is not None:
            ident = {**ident, "workspaceId": local_ws_id}

    mismatches = verify_server_identity(ident, caps, server_workspace_id=server_ws_id)
    if mismatches:
        if not allow_fallback:
            raise LocalReuseError(409, "identity_mismatch", f"mismatched fields: {', '.join(mismatches)}")
        return None

    payload_obj = build_payload(ident)
    body_bytes = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body_bytes) > LOCAL_CLI_OP_MAX_BYTES:
        if not allow_fallback:
            raise LocalReuseError(413, "body_too_large", "inline payload exceeds 256 KiB limit")
        return None

    # Step 2: Execute the whitelisted inline payload on `/api/local/cli-op`.
    post_headers = {
        **base_headers,
        "Content-Type": "application/json",
        "Content-Length": str(len(body_bytes)),
    }
    try:
        status, raw = requester("POST", f"{base_url}/api/local/cli-op", post_headers, body_bytes, timeout)
    except Exception:
        return None
    if status != 200:
        if not allow_fallback:
            code = "local_reuse_failed"
            try:
                err_doc = json.loads(raw.decode("utf-8"))
                detail = err_doc.get("detail") if isinstance(err_doc, dict) else None
                if isinstance(detail, dict) and isinstance(detail.get("error"), dict):
                    code = str(detail["error"].get("code") or code)
                elif isinstance(err_doc, dict) and isinstance(err_doc.get("error"), dict):
                    code = str(err_doc["error"].get("code") or code)
            except Exception:
                pass
            raise LocalReuseError(status, code, f"/api/local/cli-op returned HTTP {status}")
        return None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(doc, dict) or doc.get("ok") is not True:
        return None
    resp_ident = doc.get("identity")
    if not isinstance(resp_ident, dict):
        if not allow_fallback:
            raise LocalReuseError(502, "response_identity_missing", "daemon response missing identity block")
        return None
    for key in ("webProtocolVersion", "season", "rule", "calcEngineDigest", "sourceFingerprints", "dexDataDigest"):
        if resp_ident.get(key) != ident.get(key):
            if not allow_fallback:
                raise LocalReuseError(409, "identity_mismatch", f"response identity.{key} drifted from request")
            return None
    if ident.get("workspaceId") is not None and resp_ident.get("workspaceId") != ident.get("workspaceId"):
        if not allow_fallback:
            raise LocalReuseError(409, "identity_mismatch", "response workspaceId drifted from request")
        return None
    return doc, ident


def try_local_serve_op(
    op: str,
    params: dict[str, Any] | None = None,
    *,
    expected_identity: dict[str, Any] | None = None,
    daemon_info: dict[str, Any] | None = None,
    timeout: float = 120.0,
    probe_timeout: float = 1.5,
    http_requester: Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, bytes]] | None = None,
    allow_fallback: bool = True,
) -> dict[str, Any] | None:
    """Attempt to execute one whitelisted read-only `team` op through a verified local `pcui serve`.

    Returns `{"ok": True, "reused": True, "op": norm_op, "entry": ..., "identity": ...}` on verified
    local reuse, or `None` when disabled, unreachable, non-loopback, unauthorized, or
    identity-mismatched (caller transparently falls back to offline execution).
    """
    if local_reuse_disabled():
        return None
    norm_op = normalize_cli_op_name(op)
    if norm_op is None or norm_op not in LOCAL_CLI_OP_WHITELIST:
        if not allow_fallback:
            raise LocalReuseError(400, "op_not_allowed", f"operator {op!r} is not whitelisted for local reuse")
        return None
    clean_params = dict(params or {})

    def _build(ident: dict[str, Any]) -> dict[str, Any]:
        obj = {"op": norm_op, "params": clean_params, "identity": ident}
        validate_cli_op_request(obj)
        return obj

    try:
        executed = _execute_local_reuse_http(
            _build,
            expected_identity=expected_identity,
            daemon_info=daemon_info,
            timeout=timeout,
            probe_timeout=probe_timeout,
            http_requester=http_requester,
            allow_fallback=allow_fallback,
        )
    except LocalReuseError:
        if not allow_fallback:
            raise
        return None
    if executed is None:
        return None
    doc, _ = executed
    entry = doc.get("entry")
    if not isinstance(entry, dict):
        return None
    # Verify response operator matches the request (P2 #09).
    if doc.get("op") != norm_op or normalize_cli_op_name(entry.get("op")) != norm_op:
        if not allow_fallback:
            raise LocalReuseError(502, "response_op_mismatch", f"daemon answered op={doc.get('op')!r} for requested {norm_op!r}")
        return None
    return {
        "ok": True,
        "reused": True,
        "op": norm_op,
        "entry": entry,
        "identity": doc["identity"],
    }


def try_local_serve_session(
    ops: list[dict[str, Any]],
    *,
    expected_identity: dict[str, Any] | None = None,
    daemon_info: dict[str, Any] | None = None,
    timeout: float = 180.0,
    probe_timeout: float = 1.5,
    http_requester: Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, bytes]] | None = None,
    allow_fallback: bool = True,
) -> dict[str, Any] | None:
    """Attempt to execute a batch of whitelisted read-only `team` session steps on local `pcui serve`.

    Returns `{"ok": True, "reused": True, "ops": [...], "entries": [...], "identity": ...}` on
    verified local reuse, or `None` for transparent offline fallback.
    """
    if local_reuse_disabled():
        return None
    if not isinstance(ops, list) or not ops or len(ops) > LOCAL_CLI_SESSION_MAX_OPS:
        if not allow_fallback:
            raise LocalReuseError(400, "bad_input", "ops must be a non-empty list within batch limits")
        return None

    expected_ops: list[str] = []
    for step in ops:
        if not isinstance(step, dict):
            if not allow_fallback:
                raise LocalReuseError(400, "bad_input", "each session step must be a JSON object")
            return None
        norm_op = normalize_cli_op_name(step.get("op"))
        if norm_op is None or norm_op not in LOCAL_CLI_OP_WHITELIST:
            if not allow_fallback:
                raise LocalReuseError(400, "op_not_allowed", f"operator {step.get('op')!r} is not whitelisted for local reuse")
            return None
        expected_ops.append(norm_op)

    def _build(ident: dict[str, Any]) -> dict[str, Any]:
        obj = {"ops": ops, "identity": ident}
        validate_cli_session_request(obj)
        return obj

    try:
        executed = _execute_local_reuse_http(
            _build,
            expected_identity=expected_identity,
            daemon_info=daemon_info,
            timeout=timeout,
            probe_timeout=probe_timeout,
            http_requester=http_requester,
            allow_fallback=allow_fallback,
        )
    except LocalReuseError:
        if not allow_fallback:
            raise
        return None
    if executed is None:
        return None
    doc, _ = executed
    entries = doc.get("entries")
    resp_ops = doc.get("ops")
    if (
        not isinstance(entries, list)
        or not isinstance(resp_ops, list)
        or len(entries) != len(expected_ops)
        or resp_ops != expected_ops
    ):
        if not allow_fallback:
            raise LocalReuseError(502, "response_op_mismatch", "daemon batch response ops did not match request")
        return None
    for want_op, entry in zip(expected_ops, entries):
        if not isinstance(entry, dict) or normalize_cli_op_name(entry.get("op")) != want_op:
            if not allow_fallback:
                raise LocalReuseError(502, "response_op_mismatch", f"daemon step op mismatch for {want_op!r}")
            return None
    return {
        "ok": True,
        "reused": True,
        "ops": expected_ops,
        "entries": entries,
        "identity": doc["identity"],
    }
