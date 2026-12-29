"""Dynamic OpenRouter free-model selection — resilient to the volatile free pool.

The free pool churns: models throttle, go paid, or return non-JSON (e.g. NVIDIA Nemotron
wraps reasoning around the answer). A *static* COUNCIL_MODELS list silently shrinks when a
member dies and can drop the council below quorum. Instead we discover live members at run
time:

  1. fetch the current free list (`/api/v1/models`)
  2. drop obviously-unfit variants (reasoning/thinking, vision/omni, code-only, guard, nemotron)
  3. health-probe candidates IN PARALLEL with the real classify prompt (keep only those that
     return parseable JSON)
  4. pick N that answered, maximizing PROVIDER diversity (uncorrelated votes)

Cached (in-process + disk, both TTL-bounded and size-validated) so a run probes once. Fallback
chain (in council_judge): dynamic selection -> the configured static list -> gemini-only ->
abstain. So a dead model is replaced, never silently lost — and a total-pool outage degrades
to needs_review, not a wrong answer. `_param_size` is only a weak ranking proxy; the probe is
the real gate. Put `auto` / `auto:k` in COUNCIL_MODELS, e.g. `gemini,auto:2`.
"""

from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

_MODELS_URL = "https://openrouter.ai/api/v1/models"
_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
_CACHE_PATH = Path(__file__).resolve().parent.parent / ".model_pool_cache.json"
_CACHE_TTL_S = 6 * 3600          # re-probe at most every 6h
_PROBE_POOL = 14                 # how many ranked candidates to probe per selection
_PROBE_TIMEOUT_S = 10            # a live model answers in a few seconds; drop hangs fast
_UNTAGGED_RANK = 40.0            # neutral rank for ids without a '<n>b' param hint (capable generalists)

# Unfit variants for a structured-JSON vote. Word-token match (not raw substring) for the
# ambiguous ones so "envision"/"imagen" general models aren't dropped; "nemotron" wraps
# reasoning around JSON so we drop it up front rather than waste a probe slot.
_EXCLUDE_WORDS = ("thinking", "reasoning", "vision", "vl", "image", "omni", "coder", "code",
                  "guard", "safety", "embed", "rerank", "nemotron")

_mem: dict = {}                  # ckey -> (models, ts); TTL-checked like the disk cache


def _free_models(api_key: str) -> list[str]:
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    for attempt in range(3):
        try:
            data = requests.get(_MODELS_URL, headers=headers, timeout=30).json().get("data", [])
            return [m["id"] for m in data if str(m.get("id", "")).endswith(":free")]
        except (requests.RequestException, ValueError, KeyError, TypeError):
            time.sleep(2 * (attempt + 1))
    return []


def _param_size(model_id: str) -> float:
    """Weak capability proxy: the largest separator-bounded '<n>b' param hint (so a version
    like 'glm-4.6b' is less likely misread). Ids with no hint get a neutral rank, not 0 —
    untagged generalists (deepseek-chat, gemini-flash) shouldn't all sink to the bottom."""
    nums = [float(x) for x in re.findall(r"(?:^|[-_/ ])(\d+(?:\.\d+)?)\s*b(?:[-_: ]|$)", model_id.lower())]
    return max(nums) if nums else _UNTAGGED_RANK


def _provider(model_id: str) -> str:
    return model_id.split("/", 1)[0]


def _is_fit(model_id: str) -> bool:
    tokens = set(re.split(r"[-_/:. ]", model_id.lower()))
    return not (tokens & set(_EXCLUDE_WORDS))


def _ranked_candidates(free: list[str]) -> list[str]:
    """Fit candidates, biggest-first (a weak proxy; the probe is the real gate)."""
    return sorted((m for m in free if _is_fit(m)), key=_param_size, reverse=True)


def _probe_prompt() -> str:
    from .gemini import _fill_prompt
    return _fill_prompt({"name": "A", "title": "Head of Operations",
                         "headline": "Head of Operations at a software company",
                         "company": "Example Co", "industry": "Software", "tier_hint": "P1"})


def _probe(model_id: str, api_key: str, prompt: str) -> bool:
    """True iff the model is up AND returns parseable JSON with our key on the REAL prompt.
    (A model that returns valid JSON with persona_pass=null is usable — a legit abstain.)"""
    try:
        r = requests.post(
            _CHAT_URL,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"model": model_id, "messages": [{"role": "user", "content": prompt}],
                  "temperature": 0, "max_tokens": 200},
            timeout=_PROBE_TIMEOUT_S,
        )
        if r.status_code != 200:
            return False
        text = ((r.json().get("choices") or [{}])[0].get("message", {}) or {}).get("content") or ""
        text = text.strip().replace("```json", "").replace("```", "").strip()
        m = re.search(r"\{.*\}", text, re.DOTALL)
        return bool(m) and "persona_pass" in json.loads(m.group(0))
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return False


def select(n: int, api_key: str, exclude: tuple = (), use_cache: bool = True) -> list[str]:
    """Return up to `n` live, JSON-capable free models from distinct providers."""
    if not api_key or n <= 0:
        return []
    ckey = f"{n}|{','.join(sorted(exclude))}"
    if use_cache:
        mem = _mem.get(ckey)
        if mem and _fresh(mem[1]) and len(mem[0]) >= n:
            return mem[0]
        disk = _load_disk_cache(ckey, n)
        if disk is not None:
            _mem[ckey] = (disk, time.time())
            return disk

    candidates = [m for m in _ranked_candidates(_free_models(api_key)) if m not in exclude][:_PROBE_POOL]
    if not candidates:
        return []
    prompt = _probe_prompt()
    healthy = []
    with ThreadPoolExecutor(max_workers=len(candidates)) as pool:  # probe all at once
        for model_id, ok in zip(candidates, pool.map(lambda m: _probe(m, api_key, prompt), candidates)):
            if ok:
                healthy.append(model_id)

    chosen, seen = [], set()
    for m in healthy:                          # 1 per provider first (uncorrelated votes)
        if _provider(m) not in seen:
            chosen.append(m)
            seen.add(_provider(m))
        if len(chosen) == n:
            break
    for m in healthy:                          # then fill toward n if too few providers
        if len(chosen) == n:
            break
        if m not in chosen:
            chosen.append(m)

    # Only cache a selection that actually MET the request — never pin a sub-quorum result
    # (else a transient outage would force needs_review for the whole TTL after recovery).
    if use_cache and len(chosen) >= n:
        _mem[ckey] = (chosen, time.time())
        _save_disk_cache(ckey, chosen)
    return chosen


def _fresh(ts: float) -> bool:
    """Wall-clock TTL with a lower bound, so a backward clock jump / future stamp expires."""
    return 0 <= (time.time() - ts) < _CACHE_TTL_S


def _load_disk_cache(ckey: str, n: int) -> list[str] | None:
    try:
        c = json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
        if not isinstance(c, dict):
            return None
        e = c.get(ckey)
        if isinstance(e, dict) and _fresh(e.get("ts", 0)) and isinstance(e.get("models"), list) \
                and len(e["models"]) >= n:
            return e["models"]
    except (FileNotFoundError, json.JSONDecodeError, ValueError, TypeError):
        pass
    return None


def _save_disk_cache(ckey: str, models: list[str]) -> None:
    try:
        raw = json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
        c = raw if isinstance(raw, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError):
        c = {}
    c[ckey] = {"models": models, "ts": time.time()}
    try:                                       # atomic: write temp then replace (no torn reads)
        tmp = _CACHE_PATH.with_suffix(_CACHE_PATH.suffix + ".tmp")
        tmp.write_text(json.dumps(c, indent=2), encoding="utf-8")
        os.replace(tmp, _CACHE_PATH)
    except OSError:
        pass


def _slot_k(token: str) -> int:
    """Models requested by an `auto`/`auto:k` slot. Malformed/<=0 -> 0 (the slot is dropped)."""
    if token == "auto":
        return 1
    suffix = token.split(":", 1)[1] if ":" in token else ""
    try:
        return max(0, int(suffix))
    except ValueError:
        return 1                               # `auto:x` (typo) -> ask for 1, don't crash


def resolve(models: tuple, api_key: str) -> list[str]:
    """Expand `auto` / `auto:k` tokens in a COUNCIL_MODELS list into live model ids.

    Explicit ids (and "gemini") are kept as-is; auto slots are filled with dynamically
    selected free models not already pinned. Any unfillable/zero auto slot is DROPPED — a
    raw `auto`/`auto:0` token must never reach the API as a model id. Order is preserved.
    NOTE: provider diversity is enforced for auto-selected members; pinned explicit ids are
    the operator's responsibility (pinning two same-provider ids gives correlated votes)."""
    is_auto = lambda m: m == "auto" or m.startswith("auto:")
    if not any(is_auto(m) for m in models):
        return list(models)
    want = sum(_slot_k(m) for m in models if is_auto(m))
    explicit = [m for m in models if not is_auto(m)]
    picked = iter(select(want, api_key, exclude=tuple(m for m in explicit if m != "gemini")) if want else [])
    out = []
    for m in models:
        if is_auto(m):
            out.extend(x for x in (next(picked, None) for _ in range(_slot_k(m))) if x)
        else:
            out.append(m)
    return out
