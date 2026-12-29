"""Dispatch the ambiguous-tail adjudication to the configured LLM judge.

JUDGE_MODE selects the strategy; all three return the same adjudication shape, so
`decision.py` is agnostic:
    "gemini"  -> a single Gemini call (fast, cheap, default)
    "council" -> a multi-model OpenRouter vote with earned confidence + audit log
    "off"     -> no LLM; the ambiguous tail goes to needs_review (fully deterministic)
"""

from __future__ import annotations

from .config import Config


def adjudicate(profile: dict, cfg: Config) -> dict:
    if cfg.judge_mode == "off":
        return {
            "available": False, "persona_pass": None,
            "persona_reason": "LLM judge disabled (JUDGE_MODE=off) -> needs_review",
            "industry_tier": None, "industry_reason": "judge off",
            "ambiguous": True, "error": "off",
        }
    if cfg.judge_mode == "council":
        from . import council_judge
        return council_judge.adjudicate(profile, cfg)
    from . import gemini
    return gemini.adjudicate(profile, cfg)
