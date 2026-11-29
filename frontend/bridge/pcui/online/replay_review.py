"""Optional post-match LLM review synthesis grounded strictly in deterministic replay facts.

Only invoked on explicit `includeLlmReview: true` during `/end`, reusing the site's shared
`LlmProvider`, daily token breaker, per-API-key token budget, and `prose_gate` entity check.
Any model or gate failure degrades ONLY `llmReview` while preserving the full deterministic summary.
"""
from __future__ import annotations

import json
from typing import Any

from . import prose_gate
from .provider import LlmProvider, LlmUnavailable

REPLAY_REVIEW_PESSIMISTIC_TOKENS = 16_000
REPLAY_REVIEW_MAX_TOKENS = 1000
REPLAY_REVIEW_TIMEOUT = 45.0

_LANG_PROMPTS = {
    "zh": "Simplified Chinese (简体中文)",
    "ja": "Japanese (日本語)",
    "en": "English",
}


def _compact_fact_pack(summary: dict[str, Any]) -> dict[str, Any]:
    foes = []
    for f in summary.get("foeFinalAnalysis") or []:
        inf = f.get("inference") or {}
        rt = f.get("realTeamPosterior") or {}
        foes.append({
            "species": f.get("battleForm") or f.get("species"),
            "brought": f.get("brought"),
            "fainted": f.get("fainted"),
            "exposed": f.get("exposed"),
            "liveSpeed": inf.get("liveSpeed"),
            "topNatureShares": (inf.get("natureShares") or [])[:3],
            "topRealTeamSets": [
                {
                    "battleForm": s.get("battleForm"),
                    "item": s.get("item"),
                    "ability": s.get("ability"),
                    "nature": s.get("nature"),
                    "moves": s.get("moves"),
                    "probability": s.get("probability"),
                }
                for s in (rt.get("candidateSets") or [])[:2]
            ],
        })
    return {
        "winner": summary.get("winner"),
        "reason": summary.get("reason"),
        "environment": {
            "season": (summary.get("environment") or {}).get("season"),
            "rule": (summary.get("environment") or {}).get("rule"),
            "format": (summary.get("environment") or {}).get("format"),
        },
        "timeline": (summary.get("timeline") or [])[:30],
        "keyTurningPoints": (summary.get("keyTurningPoints") or [])[:15],
        "foes": foes,
    }


def generate_llm_review(
    provider: LlmProvider,
    summary: dict[str, Any],
    *,
    lang: str = "zh",
) -> tuple[dict[str, Any], int]:
    """Return `(llmReview_dto, actual_tokens_spent)`."""
    fact_pack = _compact_fact_pack(summary)
    authority = json.dumps(fact_pack, ensure_ascii=False, separators=(",", ":"))
    lang_label = _LANG_PROMPTS.get(lang, _LANG_PROMPTS["zh"])

    system = (
        "You are a factual post-match Pokemon Champions replay analyst. "
        f"Write a concise post-match review in {lang_label} grounded ONLY in the supplied JSON facts. "
        "Cover: (1) how the opponent's hidden items, abilities, moves, Mega and speed/SP clues unfolded turn by turn; "
        "(2) key turning points supported by the timeline; (3) most likely remaining unrevealed slots based on the provided posteriors. "
        "Rules: Keep ALL Pokemon, move, item, ability and nature names in exact English canonical spelling as given in the JSON. "
        "Never invent moves, items, numbers or Pokemon not present in the facts. Do not output percentage signs."
    )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": "Post-match deterministic facts:\n" + authority},
    ]

    total_tokens = 0
    model_name: str | None = None
    try:
        res = provider.chat(
            messages,
            [],
            max_tokens=REPLAY_REVIEW_MAX_TOKENS,
            tool_choice="none",
            timeout=REPLAY_REVIEW_TIMEOUT,
        )
        if res.usage_known:
            total_tokens += int(res.prompt_tokens or 0) + int(res.completion_tokens or 0)
        else:
            total_tokens = max(total_tokens, REPLAY_REVIEW_PESSIMISTIC_TOKENS)
        model_name = res.model
        text = str((res.message or {}).get("content") or "").strip()
        if not text:
            return {"status": "degraded", "content": None, "errorCode": "empty_response", "model": model_name}, total_tokens

        # Run shared prose gate; allow at most one corrective retry, then salvage or degrade honestly.
        issues = prose_gate.problems(text, lang, authority, allow_percentages=False)
        if issues:
            messages.append({"role": "assistant", "content": text})
            messages.append({
                "role": "user",
                "content": "Fix these grounding issues and return the revised review directly: "
                + "; ".join(msg for _, msg in issues),
            })
            res2 = provider.chat(
                messages,
                [],
                max_tokens=REPLAY_REVIEW_MAX_TOKENS,
                tool_choice="none",
                timeout=REPLAY_REVIEW_TIMEOUT,
            )
            if res2.usage_known:
                total_tokens += int(res2.prompt_tokens or 0) + int(res2.completion_tokens or 0)
            else:
                total_tokens = max(total_tokens, REPLAY_REVIEW_PESSIMISTIC_TOKENS)
            model_name = res2.model or model_name
            text = prose_gate.untranslate(str((res2.message or {}).get("content") or "").strip())
            issues = prose_gate.problems(text, lang, authority, allow_percentages=False)

        if issues:
            codes = {c for c, _ in issues}
            if codes <= prose_gate.SALVAGEABLE:
                cleaned, kept = prose_gate.salvage(text, authority)
                if kept >= 2 and cleaned:
                    return {"status": "ok", "content": cleaned, "errorCode": None, "model": model_name}, total_tokens
            return {"status": "degraded", "content": None, "errorCode": "prose_gate_failed", "model": model_name}, total_tokens

        return {"status": "ok", "content": text, "errorCode": None, "model": model_name}, total_tokens
    except LlmUnavailable as exc:
        return {"status": "degraded", "content": None, "errorCode": "llm_unavailable", "model": model_name}, total_tokens
    except Exception:
        return {"status": "degraded", "content": None, "errorCode": "llm_review_failed", "model": model_name}, total_tokens
