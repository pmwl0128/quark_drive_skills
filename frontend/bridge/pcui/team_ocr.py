"""Public two-screenshot team OCR boundary shared by the local Console and online API."""
from __future__ import annotations

import sys
from typing import Callable
from fastapi import HTTPException

from .paths import SKILLS_ROOT

OCR_MAX_BODY = 6 * 1024 * 1024


def skill():
    scripts = str(SKILLS_ROOT / "pokemon-champions-team/scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import team_image_ocr
    return team_image_ocr


def is_available() -> bool:
    try:
        return bool(skill().shared_engine().is_available())
    except Exception:
        return False


def ocr_generation() -> str | None:
    try:
        mod = skill()
        return mod.ocr_generation(mod.shared_engine().model_dir)
    except Exception:
        return None


def resolve(
    body: dict,
    consume: Callable[[], None] | None = None,
    on_stage: Callable[[str], None] | None = None,
    record_tokens: Callable[[int], None] | None = None,
) -> dict:
    if (not isinstance(body, dict)
            or set(body) - {"images", "format"}
            or body.get("format") not in ("single", "double")):
        raise HTTPException(400, {"error": {"code": "bad_input", "message": "images and format are required"}})
    images = body.get("images")
    service = skill()
    if not isinstance(images, list) or len(images) != 2:
        raise HTTPException(400, {"error": {"code": "need_two_images",
                                            "message": service.ERROR_MESSAGES["need_two_images"]}})
    try:
        if consume is not None:
            consume()
        raw = service.recognize_base64_pair(images, on_stage=on_stage)
        if record_tokens is not None and raw.get("vlm_tokens"):
            record_tokens(int(raw["vlm_tokens"]))
        return {
            "schema": "team-ocr.v1",
            "lang": raw["lang"],
            "source": raw["source"],
            "warnings": list(raw.get("warnings") or []),
            "team": {
                "schema_version": 1,
                "format": body["format"],
                "pokemon": [
                    {
                        "species": m["species"],
                        "item": m.get("item") or None,
                        "ability": m.get("ability") or None,
                        "nature": m.get("nature") or None,
                        "moves": list(m.get("moves") or []),
                        "spread": dict(m.get("spread") or {}),
                    }
                    for m in raw["pokemon"]
                ],
            },
        }
    except service.TeamOcrError as exc:
        raise HTTPException(exc.status, {"error": {"code": exc.code, "message": str(exc)}}) from None
