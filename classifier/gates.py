"""Deterministic hard gates: company size and person geography.

Pure functions, no I/O, no model calls. Each returns `{"pass": bool|None, "value", "reason"}`.
`pass=None` means the input was missing -> needs_review (never guess firmographics).
"""

from __future__ import annotations

import math
import re

# Spellings that mean the same country. Anything else is compared as written.
_COUNTRY_ALIASES = {
    "united states": ("us", "usa", "u.s.", "u.s.a.", "america", "united states of america"),
    "united kingdom": ("uk", "u.k.", "gb", "great britain", "england", "scotland", "wales"),
    "united arab emirates": ("uae", "u.a.e."),
    "netherlands": ("the netherlands", "holland"),
}
_CANONICAL = {alias: name for name, aliases in _COUNTRY_ALIASES.items() for alias in aliases}


def canonical_country(value) -> str:
    s = str(value or "").strip().lower()
    return _CANONICAL.get(s, s)


def to_int(value) -> int | None:
    """Coerce a headcount that arrives as int / float / "12,000" / "10K" / "1.2M" / "5001+" /
    "1001-5000" (range -> low end). Anything unparseable, negative or non-finite -> None."""
    if value is None or isinstance(value, bool):  # bool is an int subclass, not a count
        return None
    if isinstance(value, (int, float)):
        return int(value) if math.isfinite(value) and value >= 0 else None
    s = str(value).strip().replace(",", "")
    s = re.split(r"[-–+]", s)[0].strip()
    mult = 1
    if s and s[-1].lower() in ("k", "m", "b"):
        mult = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}[s[-1].lower()]
        s = s[:-1].strip()
    try:
        f = float(s)
    except (ValueError, OverflowError):
        return None
    return int(f * mult) if math.isfinite(f) else None


def size_gate(emp_count, low: int | None, high: int | None = None) -> dict:
    """PASS if low <= employees <= high; a limit of None is open. No limits -> always PASS."""
    n = to_int(emp_count)
    if low is None and high is None:
        return {"pass": True, "value": n, "reason": "No size limit in profile"}
    if n is None:
        return {"pass": None, "value": None, "reason": "Employee count missing -> needs_review"}
    if low is not None and n < low:
        return {"pass": False, "value": n, "reason": f"{n:,} employees < {low:,}"}
    if high is not None and n > high:
        return {"pass": False, "value": n, "reason": f"{n:,} employees > {high:,}"}
    return {"pass": True, "value": n, "reason": f"{n:,} employees is within range"}


def geo_gate(country, allowed: list[str]) -> dict:
    """PASS if the PERSON is in an allowed country (person location, not company HQ)."""
    raw = str(country or "").strip()
    if not allowed:
        return {"pass": True, "value": raw or None, "reason": "No country limit in profile"}
    if not raw:
        return {"pass": None, "value": None, "reason": "Person country missing -> needs_review"}
    if canonical_country(raw) in {canonical_country(c) for c in allowed}:
        return {"pass": True, "value": raw, "reason": f"Person based in {raw}"}
    return {"pass": False, "value": raw, "reason": f"Person based outside target countries ({raw})"}
