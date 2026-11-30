"""Debugging & benchmarking CLI for the Replay Inference API (`python -m pcui replay ...`).

Supports both:
  - Direct in-process replay execution (no server needed; ideal for testing real recordings)
  - Remote HTTP API replay execution (`--endpoint https://... --api-key qdk_...`)
  - Tiered payload/latency benchmark (`full` vs `standard` vs `compact`) for server capacity tuning
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .eval_batch import evaluate_snapshot_batch, format_eval_summary
from .session import ReplaySession
from .showdown_adapter import parse_full_showdown_log


def _load_mine_team_file(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        if isinstance(raw.get("mineTeam"), list):
            return raw["mineTeam"]
        if isinstance(raw.get("members"), list):
            return raw["members"]
        if isinstance(raw.get("team"), list):
            return raw["team"]
        if isinstance((raw.get("start") or {}).get("mineTeam"), list):
            return raw["start"]["mineTeam"]
    raise SystemExit(f"Could not find mineTeam array in {path}")


def _load_replay_doc(ns) -> dict[str, Any]:
    if getattr(ns, "showdown_log", None):
        if not getattr(ns, "mine_team", None):
            raise SystemExit("--mine-team is required when using --showdown-log")
        log_path = Path(ns.showdown_log)
        raw_text = log_path.read_text(encoding="utf-8")
        raw_log: Any = json.loads(raw_text) if log_path.suffix.lower() == ".json" else raw_text
        mine_team = _load_mine_team_file(Path(ns.mine_team))
        return parse_full_showdown_log(
            raw_log,
            mine_team=mine_team,
            perspective=getattr(ns, "perspective", "p1") or "p1",
        )
    if not getattr(ns, "input", None):
        raise SystemExit("Either --input or --showdown-log is required")
    return json.loads(Path(ns.input).read_text(encoding="utf-8"))


def _http_json(url: str, method: str, api_key: str | None, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise SystemExit(f"HTTP {exc.code} from {url}: {body}") from exc


def _print_turn_brief(resp: dict[str, Any], *, elapsed_ms: float, payload_bytes: int) -> None:
    s = resp["session"]
    print(f"\n=== Turn {s['turn']} (rev={s['revision']}, detail={s['detailLevel']}, {elapsed_ms:.1f}ms, {payload_bytes/1024:.1f} KB) ===")
    for d in resp.get("deductions") or []:
        print(f"  [deduction:{d['ruleId']}] {d['summary']}")
    for f in resp.get("foeAnalysis") or []:
        if not f.get("brought") and not f.get("activeSlot"):
            continue
        exp = f["exposed"]
        inf = f["inference"]
        spd = inf.get("liveSpeed") or {}
        top_set = (f.get("representativeSets") or [{}])[0]
        print(
            f"  Foe {f['battleForm']} (slot={f['activeSlot']}, hp={f['hp']}) | "
            f"item={exp['item']} ab={exp['ability']} moves={exp['moves']} | "
            f"spd=[{spd.get('minSpeed')}..{spd.get('maxSpeed')}] | "
            f"topSet={top_set.get('item')}/{top_set.get('ability')}/{top_set.get('nature')} ({top_set.get('source')})"
        )
    matchups = resp.get("matchups") or {}
    pairs = matchups.get("pairs") or []
    if pairs:
        print(f"  Matchups ({matchups.get('scope')}, {len(pairs)} pairs):")
        for p in pairs[:4]:
            v0 = (p.get("variants") or [{}])[0]
            sm = v0.get("summary") or {}
            sp = v0.get("speed") or {}
            print(
                f"    {p['mineSpecies']} vs {p['foeSpecies']}: "
                f"spd {sp.get('mine')} vs {sp.get('foe')} ({sp.get('actsFirst')}) | "
                f"off={sm.get('bestOffenseMove')} ({sm.get('bestOffenseMaxPct')}%) | "
                f"inc={sm.get('bestIncomingMove')} ({sm.get('bestIncomingMaxPct')}%)"
            )
    for w in resp.get("warnings") or []:
        print(f"  [warn] {w}")


def run_replay_cli(ns) -> int:
    if ns.action == "eval":
        eval_dir = getattr(ns, "dir", None)
        eval_input = getattr(ns, "input", None)
        if eval_dir:
            root = Path(eval_dir)
            if not root.is_dir():
                raise SystemExit(f"eval --dir not found: {root}")
            pattern = getattr(ns, "pattern", None) or "*_snapshot.json"
            paths = sorted(p for p in root.glob(pattern) if p.is_file())
        elif eval_input:
            p_in = Path(eval_input)
            if not p_in.is_file():
                raise SystemExit(f"eval --input not found: {p_in}")
            paths = [p_in]
        else:
            raise SystemExit("eval requires --dir <snapshot_dir> or --input <snapshot.json>")
        limit = getattr(ns, "limit", None)
        if limit is not None and limit > 0:
            paths = paths[:limit]
        if not paths:
            raise SystemExit("No snapshot files matched for eval")
        report = evaluate_snapshot_batch(
            paths,
            check_zod=not bool(getattr(ns, "no_zod", False)),
            lenient_legacy=bool(getattr(ns, "lenient_legacy", False)),
            verbose_progress=not bool(getattr(ns, "json", False)),
        )
        if ns.out:
            Path(ns.out).parent.mkdir(parents=True, exist_ok=True)
            Path(ns.out).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if ns.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(format_eval_summary(report))
        return 0

    doc = _load_replay_doc(ns)
    start_req = dict(doc["start"])
    turns = doc.get("turns") or []

    if ns.action == "benchmark":
        rows = []
        for level in ("full", "standard", "compact"):
            for scope in ("full_team", "active"):
                t_start = time.monotonic()
                req = {
                    **start_req,
                    "options": {
                        **(start_req.get("options") or {}),
                        "detailLevel": level,
                        "matchupScope": scope,
                        "includeMatchedTeams": (level == "full"),
                    },
                }
                sess = ReplaySession(start_request=req)
                init_resp = sess.initial_response()
                bytes_list = [len(json.dumps(init_resp, ensure_ascii=False).encode("utf-8"))]
                turn_ms: list[float] = []
                for t in turns:
                    t0 = time.monotonic()
                    resp = sess.step_turn({
                        "expectedRevision": sess.revision,
                        **t,
                        "detailLevel": level,
                        "matchupScope": scope,
                    })
                    turn_ms.append((time.monotonic() - t0) * 1000.0)
                    bytes_list.append(len(json.dumps(resp, ensure_ascii=False).encode("utf-8")))
                summary = sess.finish(winner=doc.get("winner", "unknown"))
                sum_bytes = len(json.dumps(summary, ensure_ascii=False).encode("utf-8"))
                rows.append({
                    "detailLevel": level,
                    "matchupScope": scope,
                    "turns": len(turns),
                    "totalMs": round((time.monotonic() - t_start) * 1000.0, 1),
                    "avgTurnMs": round(sum(turn_ms) / max(1, len(turn_ms)), 1),
                    "maxTurnMs": round(max(turn_ms, default=0.0), 1),
                    "avgResponseKB": round((sum(bytes_list) / len(bytes_list)) / 1024.0, 1),
                    "maxResponseKB": round(max(bytes_list) / 1024.0, 1),
                    "summaryKB": round(sum_bytes / 1024.0, 1),
                })
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    # `run` sub-action (local or remote HTTP API)
    opts = dict(start_req.get("options") or {})
    if ns.detail:
        opts["detailLevel"] = ns.detail
    if ns.scope:
        opts["matchupScope"] = ns.scope
    if ns.matched_teams:
        opts["includeMatchedTeams"] = True
    if ns.localize:
        opts["localize"] = ns.localize
    start_req["options"] = opts

    timeline_out: list[dict[str, Any]] = []
    if ns.endpoint:
        base = ns.endpoint.rstrip("/")
        t0 = time.monotonic()
        r0 = _http_json(f"{base}/api/replay/v1/sessions", "POST", ns.api_key, start_req)
        sid = r0["session"]["sessionId"]
        rev = r0["session"]["revision"]
        timeline_out.append(r0)
        if not ns.json:
            _print_turn_brief(r0, elapsed_ms=(time.monotonic() - t0) * 1000.0, payload_bytes=len(json.dumps(r0).encode("utf-8")))
        for t in turns:
            t0 = time.monotonic()
            resp = _http_json(
                f"{base}/api/replay/v1/sessions/{sid}/turn",
                "POST",
                ns.api_key,
                {"expectedRevision": rev, **t},
            )
            rev = resp["session"]["revision"]
            timeline_out.append(resp)
            if not ns.json:
                _print_turn_brief(resp, elapsed_ms=(time.monotonic() - t0) * 1000.0, payload_bytes=len(json.dumps(resp).encode("utf-8")))
        summary = _http_json(
            f"{base}/api/replay/v1/sessions/{sid}/end",
            "POST",
            ns.api_key,
            {"expectedRevision": rev, "winner": doc.get("winner", "unknown"), "includeLlmReview": bool(ns.llm_review)},
        )
    else:
        t0 = time.monotonic()
        sess = ReplaySession(start_request=start_req)
        r0 = sess.initial_response()
        timeline_out.append(r0)
        if not ns.json:
            _print_turn_brief(r0, elapsed_ms=(time.monotonic() - t0) * 1000.0, payload_bytes=len(json.dumps(r0).encode("utf-8")))
        for t in turns:
            t0 = time.monotonic()
            resp = sess.step_turn({"expectedRevision": sess.revision, **t})
            timeline_out.append(resp)
            if not ns.json:
                _print_turn_brief(resp, elapsed_ms=(time.monotonic() - t0) * 1000.0, payload_bytes=len(json.dumps(resp).encode("utf-8")))
        summary = sess.finish(winner=doc.get("winner", "unknown"))

    out_bundle = {"turns": timeline_out, "summary": summary}
    if ns.out:
        Path(ns.out).write_text(json.dumps(out_bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if ns.json:
        print(json.dumps(out_bundle, ensure_ascii=False, indent=2))
    else:
        print(f"\n=== Summary: winner={summary['winner']}, turningPoints={len(summary['keyTurningPoints'])}, llm={summary['llmReview']['status']} ===")
    return 0
