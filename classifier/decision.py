"""Assemble + validate the Decision Object; compute earned confidence.

Order: org page -> excluded company -> size/geo gates -> missing data -> persona
(rules, then the LLM judge for the ambiguous tail) -> tier -> verdict.

Never raises: any unexpected error yields a well-formed needs_review object.
"""

from __future__ import annotations

import json
from functools import lru_cache

from jsonschema import Draft7Validator

from . import gates, industry, persona, seniority
from .config import Config, SCHEMA_PATH, profile, size_limits


def is_org_page(linkedin_url: str) -> bool:
    """True if a LinkedIn organization page engaged (/company/ or /school/), not a person."""
    u = (linkedin_url or "").lower()
    return "/company/" in u or "/school/" in u


@lru_cache(maxsize=1)
def _validator() -> Draft7Validator:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return Draft7Validator(schema)


# ── confidence (earned, never asked) ─────────────────────────────────────────

def _size_margin(size_gate: dict) -> float:
    """1.0 when headcount is far from both limits, down to 0.5 right on one."""
    n = size_gate.get("value")
    limits = [x for x in size_limits() if x]
    if not limits:
        return 1.0
    if n is None:
        return 0.0
    return min(min(1.0, 0.5 + 0.5 * abs(n - x) / x) for x in limits)


def _geo_margin(geo_gate: dict) -> float:
    return 0.0 if geo_gate.get("pass") is None else 1.0


def _persona_clarity(det_decision: str, used_gemini: bool, gemini_ambiguous: bool) -> float:
    if not used_gemini:
        return 1.0 if det_decision in ("pass", "fail") else 0.5
    if gemini_ambiguous:
        return 0.3
    return 0.6


def _data_completeness(row: dict) -> float:
    present = sum(
        1 for f in ("emp_count", "country", "industry", "title")
        if row.get(f) not in (None, "", "nan")
    )
    return present / 4.0


def _confidence(cfg, row, size_g, geo_g, det_decision, used_gemini, gemini_ambiguous, cap):
    """Returns (score, signals). `cap=True` caps confidence at the needs_review ceiling
    (incomplete data that could change the verdict). A *decided* OUT passes cap=False.
    `signals` are the raw components so confidence is auditable and re-calibratable."""
    dc = _data_completeness(row)
    rm = (_size_margin(size_g) + _geo_margin(geo_g)) / 2.0
    pc = _persona_clarity(det_decision, used_gemini, gemini_ambiguous)
    signals = {"data_completeness": round(dc, 3), "rule_margin": round(rm, 3),
               "persona_clarity": round(pc, 3), "capped": bool(cap)}
    conf = cfg.w_data_completeness * dc + cfg.w_rule_margin * rm + cfg.w_persona_clarity * pc
    if cap:
        conf = min(conf, cfg.needs_review_conf_cap)
    return round(max(0.0, min(1.0, conf)), 3), signals


# ── assembly ─────────────────────────────────────────────────────────────────

def _assemble(linkedin_url, row, size_g, geo_g, ind, persona_g, verdict, priority,
              confidence, status, flags, signals=None) -> dict:
    obj = {
        "linkedin_url": linkedin_url,
        "name": row.get("name"),
        "company": row.get("company"),
        "title": row.get("title"),
        "rules": {
            "size": size_g,
            "geo": geo_g,
            "industry": {"tier": ind["tier"], "value": ind["value"], "reason": ind["reason"]},
            "persona": persona_g,
        },
        "verdict": verdict,
        "priority": priority,
        "confidence": confidence,
        "status": status,
    }
    if flags:
        obj["flags"] = flags
    if signals:
        obj["confidence_signals"] = signals
    return obj


def classify(row: dict, cfg: Config | None = None, companies: dict | None = None) -> dict:
    """Classify one engager row -> validated Decision Object. Never raises.

    `companies` (optional): a company-source corpus keyed by company_url. When given,
    firmographic claims are traced to their source and verified; a mismatch behind an
    IN routes the row to needs_review (see classifier/citations.py).
    """
    cfg = cfg or Config.from_env()
    linkedin_url = row.get("linkedin_url") or row.get("linkedinUrl") or ""
    if is_org_page(linkedin_url):
        return _org_page_object(linkedin_url, row)
    try:
        obj = _classify_inner(linkedin_url, row, cfg)
    except Exception as exc:  # absolute backstop — one well-formed row per input
        return _error_object(linkedin_url, row, f"Unhandled error: {type(exc).__name__}: {exc}")
    if companies:
        obj = _apply_citations(obj, row, companies, linkedin_url, cfg)
    return obj


def _apply_citations(obj: dict, row: dict, companies: dict, linkedin_url: str, cfg: Config) -> dict:
    """Attach provenance + verification. A hard firmographic MISMATCH behind an IN ->
    needs_review. A soft claim-grounding miss just flags + discounts confidence. The
    verification pass-rate weights confidence (fully-verified rows are unchanged)."""
    from . import citations
    sources, cflags = citations.verify(obj, row, companies)
    if sources:
        obj["sources"] = sources
    if cflags:
        obj.setdefault("flags", []).extend(cflags)
    # 1. A hard firmographic mismatch behind an IN -> needs_review (don't trust the verdict).
    if obj["verdict"] == "IN" and any(f.startswith("citation_mismatch") for f in cflags):
        obj["verdict"], obj["priority"], obj["status"] = "OUT", None, "needs_review"
    # 2. Verification-weighted confidence recorded in the signals, then
    #    re-clamp to the needs_review cap so confidence == the documented model.
    if sources:
        vpr = citations.verification_pass_rate(sources)
        if vpr is not None:
            obj.setdefault("flags", []).append(f"verification:{vpr}")
            obj["confidence"] = round(obj["confidence"] * (0.5 + 0.5 * vpr), 3)
            if isinstance(obj.get("confidence_signals"), dict):
                obj["confidence_signals"]["verification_pass_rate"] = vpr
    if obj["status"] == "needs_review":
        obj["confidence"] = min(obj["confidence"], cfg.needs_review_conf_cap)
    return _validated(obj, linkedin_url, row)


def _classify_inner(linkedin_url: str, row: dict, cfg: Config) -> dict:
    low, high = size_limits()
    size_g = gates.size_gate(row.get("emp_count"), low, high)
    geo_g = gates.geo_gate(row.get("country"), profile()["icp"].get("countries") or [])
    ind = industry.tier(row.get("company"), row.get("industry"), company_url=row.get("company_url"))
    pf = persona.evaluate(row.get("title"), row.get("headline"))
    persona_g = {"pass": pf["pass"], "value": pf["value"], "reason": pf["reason"]}
    flags = []

    n = size_g["value"]
    if n is not None and any(x and abs(n - x) <= x * cfg.size_boundary_pct for x in (low, high)):
        flags.append(f"size_boundary:{n}")

    def finish(verdict, status, *, used_llm=False, llm_ambiguous=False, cap=False):
        priority = (1 if ind["tier"] == "P1" else 2) if verdict == "IN" else None
        conf, sig = _confidence(cfg, row, size_g, geo_g, pf["decision"], used_llm, llm_ambiguous, cap=cap)
        return _validated(_assemble(
            linkedin_url, row, size_g, geo_g, ind, persona_g, verdict=verdict, priority=priority,
            confidence=conf, status=status, flags=flags, signals=sig), linkedin_url, row)

    # Dispositive exclusions first: no missing field could change these, so they are decided.
    excluded = industry.exclusion(row.get("company"), row.get("industry"), row.get("company_url"))
    if excluded:
        flags.append(f"{excluded[0]}:{excluded[1]}")
        ind = {**ind, "reason": f"EXCLUDED ({excluded[0].replace('_', ' ')}: {excluded[1]})"}
        return finish("OUT", "decided")
    if size_g["pass"] is False or geo_g["pass"] is False or pf["decision"] == "fail":
        return finish("OUT", "decided")

    # A gate input is missing and could change the verdict -> never guess firmographics.
    if size_g["pass"] is None or geo_g["pass"] is None:
        flags.append("missing_data")
        return finish("OUT", "needs_review", cap=True)

    used_llm = llm_ambiguous = False
    if pf["decision"] == "ambiguous":
        from . import judge  # lazy: keeps LLM deps optional
        adj = judge.adjudicate({
            "name": row.get("name"), "title": row.get("title"), "headline": row.get("headline"),
            "company": row.get("company"), "industry": row.get("industry"),
            "tier_hint": ind["tier"] if ind["source"] != "default" else None,
        }, cfg)
        used_llm, label = True, cfg.judge_mode
        llm_ambiguous = adj["ambiguous"] or adj["persona_pass"] is None
        persona_g = {"pass": adj["persona_pass"], "value": pf["value"],
                     "reason": f"{label}: {adj['persona_reason'] or 'abstained'}"}
        if not adj["available"]:
            flags.append(f"{label}_unavailable")
        if adj.get("council_agreement") is not None and label == "council":
            flags.append(f"council_agreement:{adj['council_agreement']}")
        if adj.get("audit_ref"):
            flags.append(f"audit:{adj['audit_ref'][:12]}")
        if ind["source"] == "default" and adj["industry_tier"] in ("P1", "P2"):
            ind = {**ind, "tier": adj["industry_tier"], "reason": f"{label}: {adj['industry_reason']}"}
        if persona_g["pass"] is None:
            return finish("OUT", "needs_review", used_llm=True, llm_ambiguous=True, cap=True)
        if persona_g["pass"] is False:
            return finish("OUT", "decided", used_llm=True, llm_ambiguous=llm_ambiguous)

    # A match in an industry the profile wants confirmed: abstain rather than assert it.
    if confirm := industry.industry_hit(row.get("industry"), "review"):
        flags.append(f"confirm_industry:{confirm}")
        return finish("OUT", "needs_review", used_llm=used_llm, llm_ambiguous=llm_ambiguous, cap=True)

    flags.append(f"seniority:{seniority.score(row.get('title'), row.get('headline'))[0]}")
    return finish("IN", "decided", used_llm=used_llm, llm_ambiguous=llm_ambiguous)


def _validated(obj: dict, linkedin_url: str, row: dict) -> dict:
    """Schema-validate; on failure, fall back to a needs_review object (never raise)."""
    errors = sorted(_validator().iter_errors(obj), key=lambda e: e.path)
    if errors:
        return _error_object(linkedin_url, row, f"Schema validation failed: {errors[0].message}")
    return obj


def _org_page_object(linkedin_url: str, row: dict) -> dict:
    """A LinkedIn organization page engaged — decided OUT, not a prospect (no person to score)."""
    reason = "LinkedIn organization page (company/school) — engaged, but not an individual"
    gate = {"pass": None, "value": None, "reason": "n/a — organization page"}
    return {
        "linkedin_url": linkedin_url or "",
        "name": row.get("name"),
        "company": row.get("company"),
        "title": row.get("title"),
        "rules": {
            "size": dict(gate),
            "geo": dict(gate),
            "industry": {"tier": None, "value": None, "reason": "n/a — organization page"},
            "persona": dict(gate),
        },
        "verdict": "OUT",
        "priority": None,
        "confidence": 1.0,
        "status": "decided",
        "flags": ["org_page"],
    }


def _error_object(linkedin_url: str, row: dict, reason: str) -> dict:
    empty_gate = {"pass": None, "value": None, "reason": reason}
    obj = {
        "linkedin_url": linkedin_url or "",
        "name": row.get("name"),
        "company": row.get("company"),
        "title": row.get("title"),
        "rules": {
            "size": dict(empty_gate),
            "geo": dict(empty_gate),
            "industry": {"tier": None, "value": None, "reason": reason},
            "persona": dict(empty_gate),
        },
        "verdict": "OUT",
        "priority": None,
        "confidence": 0.0,
        "status": "needs_review",
        "flags": ["error"],
    }
    return obj
