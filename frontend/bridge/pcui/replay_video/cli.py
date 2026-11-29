"""Command-line entry point for ingesting standard 16:9 Pokémon Champions battle recordings.

Examples:
  python -m pcui.replay_video --video single_game1.mp4 --mine-team single_mine_team.json --out snapshot.json
  python -m pcui.replay_video --video double_game1.mp4 --mine-team double_mine_team.json --endpoint http://127.0.0.1:8787
"""
from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .pipeline import ingest_battle_video


def _load_mine_team(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict):
        for k in ("mineTeam", "pokemon", "members", "team"):
            if isinstance(raw.get(k), list):
                return raw[k]
        if isinstance((raw.get("start") or {}).get("mineTeam"), list):
            return raw["start"]["mineTeam"]
    raise SystemExit(f"Could not find mineTeam list in {path}")


def _post_json(url: str, payload: dict[str, Any], api_key: str | None = None) -> dict[str, Any]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise SystemExit(f"HTTP {exc.code} from {url}: {body}") from exc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Ingest a standard 16:9 Pokémon Champions battle video into Replay API snapshot JSON.")
    ap.add_argument("--video", required=True, help="Path to clean 16:9 gameplay video (MP4/MKV/etc.)")
    ap.add_argument("--mine-team", required=True, help="JSON file containing user's complete mineTeam")
    ap.add_argument("--format", choices=("single", "double"), default=None, help="Override battle format")
    ap.add_argument("--start", type=float, default=0.0, help="Start timestamp in seconds")
    ap.add_argument("--end", type=float, default=None, help="End timestamp in seconds")
    ap.add_argument("--fps", type=float, default=2.0, help="Sampling FPS (default 2.0)")
    ap.add_argument("--foe-preview", default=None, help="Optional comma-separated opponent preview species override")
    ap.add_argument("--vlm-preview-fallback", action="store_true", help="Allow optional VLM fallback if deterministic preview recognition is incomplete")
    ap.add_argument("--no-vlm-preview", action="store_true", help="Deprecated no-op (preview recognition is deterministic and LLM-free by default)")
    ap.add_argument("--out", default=None, help="Output path for quark_drive_replay_snapshot.v1 JSON")
    ap.add_argument("--diag-out", default=None, help="Optional output path for ingestion diagnostics JSON")
    ap.add_argument("--endpoint", default=None, help="Optional /api/replay/v1 base URL to import & evaluate immediately")
    ap.add_argument("--api-key", default=None, help="Optional Bearer qdk_... key for remote --endpoint")
    ns = ap.parse_args(argv)

    mine_team = _load_mine_team(Path(ns.mine_team))
    foe_ov = [s.strip() for s in ns.foe_preview.split(",") if s.strip()] if ns.foe_preview else None

    result = ingest_battle_video(
        ns.video,
        mine_team,
        fmt=ns.format,
        start_sec=ns.start,
        end_sec=ns.end,
        fps=ns.fps,
        foe_preview_override=foe_ov,
        enable_vlm_preview=bool(ns.vlm_preview_fallback and not ns.no_vlm_preview),
    )

    out_doc = {**result.snapshot, "winner": result.winner}
    if ns.out:
        Path(ns.out).parent.mkdir(parents=True, exist_ok=True)
        Path(ns.out).write_text(json.dumps(out_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if ns.diag_out:
        Path(ns.diag_out).parent.mkdir(parents=True, exist_ok=True)
        Path(ns.diag_out).write_text(
            json.dumps(result.diagnostics.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    print(
        f"[replay_video] format={result.diagnostics.format} turns={len(result.snapshot['turns'])} "
        f"winner={result.winner} foePreview={result.snapshot['start']['foePreview']} "
        f"frames={result.diagnostics.frames_decoded} ocr={result.diagnostics.ocr_calls} "
        f"elapsed={result.diagnostics.elapsed_sec:.1f}s warnings={len(result.diagnostics.warnings)} "
        f"unparsed={len(result.diagnostics.unparsed_messages)}"
    )

    if ns.endpoint:
        base = ns.endpoint.rstrip("/")
        resp = _post_json(
            f"{base}/api/replay/v1/sessions/import",
            {"snapshot": result.snapshot, "mode": "batch_timeline", "detailLevel": "standard"},
            api_key=ns.api_key,
        )
        print(f"[replay_video] imported to {base}: timeline={len(resp.get('timeline') or [])} warnings={len(resp.get('warnings') or [])}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
