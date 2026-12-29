"""Gemini adjudication: the single fuzzy call, only for persona / ambiguous industry.

Design guarantees:
  * Called ONLY when persona is ambiguous or the industry tier is uncertain
    (the gates short-circuit first — see decision.py).
  * Degrades gracefully: no GEMINI_API_KEY -> returns `available=False` and the
    caller routes the row to needs_review. The deterministic core and the must-pass
    evals therefore run with zero network.
  * Cached on disk (keyed by model + profile fields) so re-runs and evals don't
    re-spend quota and are reproducible.
  * Rate-limited to stay under the free-tier ~15 RPM.
  * Never raises: JSON parse / schema problems get one corrective retry, then a
    safe `ambiguous` fallback.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path

from .config import Config, classify_prompt

_CACHE_PATH = Path(__file__).resolve().parent.parent / ".gemini_cache.json"
_MIN_INTERVAL_S = 4.2          # ~14 RPM, safely under the 15 RPM free cap
_REQUIRED_KEYS = {"persona_pass", "industry_tier", "ambiguous"}

_last_call_ts = 0.0
_cache: dict | None = None


def _load_cache() -> dict:
    global _cache
    if _cache is None:
        try:
            loaded = json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
            _cache = loaded if isinstance(loaded, dict) else {}  # a list/null file must not crash later
        except (FileNotFoundError, json.JSONDecodeError):
            _cache = {}
    return _cache


def _save_cache() -> None:
    if _cache is not None:
        try:                                   # atomic write — no torn reads / lost cache
            tmp = _CACHE_PATH.with_suffix(_CACHE_PATH.suffix + ".tmp")
            tmp.write_text(json.dumps(_cache, indent=2), encoding="utf-8")
            import os
            os.replace(tmp, _CACHE_PATH)
        except OSError:
            pass


def _cache_key(model: str, profile: dict) -> str:
    # Include the prompt TEMPLATE so editing the prompt invalidates stale cache entries.
    blob = "|".join([
        model,
        hashlib.sha256(classify_prompt().encode("utf-8")).hexdigest()[:12],
        str(profile.get("name", "")),
        str(profile.get("title", "")),
        str(profile.get("headline", "")),
        str(profile.get("company", "")),
        str(profile.get("industry", "")),
        str(profile.get("tier_hint", "")),
    ]).lower()
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _fill_prompt(profile: dict) -> str:
    """Substitute the {placeholders} in classify.md without touching the JSON braces."""
    prompt = classify_prompt()
    for field in ("name", "title", "headline", "company"):
        prompt = prompt.replace("{" + field + "}", str(profile.get(field) or "(unknown)"))
    prompt = prompt.replace("{industry}", str(profile.get("industry") or "(unknown)"))
    prompt = prompt.replace("{tier_hint}", str(profile.get("tier_hint") or "null"))
    return prompt


def _extract_json(text: str) -> dict | None:
    """Pull the first JSON object out of a model response (tolerates ``` fences)."""
    if not text:
        return None
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                return None
    return None


def _normalize(obj: dict) -> dict:
    """Coerce the raw model object into our adjudication shape."""
    persona = obj.get("persona_pass", None)
    if isinstance(persona, str):
        persona = {"true": True, "false": False, "null": None}.get(persona.strip().lower(), None)
    tier = obj.get("industry_tier")
    if isinstance(tier, str):
        tier = tier.strip().upper()
        tier = tier if tier in ("P1", "P2") else None
    return {
        "available": True,
        "persona_pass": persona,
        "persona_reason": str(obj.get("persona_reason", ""))[:140],
        "industry_tier": tier,
        "industry_reason": str(obj.get("industry_reason", ""))[:140],
        "ambiguous": bool(obj.get("ambiguous", False)),
        "error": None,
    }


def _unavailable(reason: str) -> dict:
    return {
        "available": False,
        "persona_pass": None,
        "persona_reason": reason,
        "industry_tier": None,
        "industry_reason": reason,
        "ambiguous": True,
        "error": reason,
    }


def _rate_limit() -> None:
    global _last_call_ts
    wait = _MIN_INTERVAL_S - (time.monotonic() - _last_call_ts)
    if wait > 0:
        time.sleep(wait)
    _last_call_ts = time.monotonic()


_TRANSIENT = {429, 500, 502, 503, 504}      # throttling / transient server errors -> retry


def _raw_call(model_name: str, api_key: str, prompt: str, tries: int = 3) -> str:
    """One generateContent call at temperature 0 via the REST API (requests).

    Uses the same endpoint + auth as the n8n workflow node — no heavy SDK
    dependency, and works with both classic (AIza…) and newer (AQ.…) key formats.

    Retries transient throttling (HTTP 429/5xx) with exponential backoff so a burst of
    ambiguous rows on the free tier degrades by *waiting*, not by dropping rows to
    needs_review. A genuine error (bad key, 4xx) still raises on the final attempt.
    """
    import requests

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0, "response_mime_type": "application/json"},
    }
    for attempt in range(1, tries + 1):
        _rate_limit()
        resp = requests.post(
            url,
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json=body,
            timeout=60,
        )
        if resp.status_code in _TRANSIENT and attempt < tries:
            time.sleep(min(8.0, 2.0 ** attempt))   # 2s, 4s backoff before the next try
            continue
        resp.raise_for_status()
        data = resp.json()
        cand = (data.get("candidates") or [{}])[0]
        parts = (cand.get("content") or {}).get("parts") or [{}]
        return (parts[0].get("text") or "").strip()
    raise RuntimeError("unreachable")  # loop either returns or raise_for_status raises


def adjudicate(profile: dict, cfg: Config) -> dict:
    """Persona + industry-tier adjudication for one ambiguous profile.

    `profile` keys: name, title, headline, company, industry, tier_hint.
    Returns the normalized adjudication dict (see module docstring).
    """
    if not cfg.gemini_api_key:
        return _unavailable("Gemini unavailable (no GEMINI_API_KEY) -> needs_review")

    cache = _load_cache()
    key = _cache_key(cfg.gemini_model, profile)
    if key in cache:
        return cache[key]

    prompt = _fill_prompt(profile)
    try:
        for attempt in (1, 2):  # one corrective retry on bad JSON
            text = _raw_call(cfg.gemini_model, cfg.gemini_api_key, prompt)
            obj = _extract_json(text)
            if obj is not None and _REQUIRED_KEYS.issubset(obj.keys()):
                result = _normalize(obj)
                cache[key] = result
                _save_cache()
                return result
            prompt = prompt + "\n\nReturn ONLY the JSON object specified above. No prose, no markdown."
        return _unavailable("Gemini returned unparseable JSON after retry -> needs_review")
    except Exception as exc:  # network/quota/SDK — never crash the pipeline
        return _unavailable(f"Gemini call failed ({type(exc).__name__}) -> needs_review")
