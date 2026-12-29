"""Account rules: company -> priority tier (P1 | P2), exclusion, or a confirm flag.

Tier precedence: strategic account -> P1; deprioritized account -> P2; prime industry -> P1;
everything else -> P2. Tier never gates; `exclusion()` does.

Companies match on the LinkedIn slug first (a stable id), then on whole words of the
normalized name, so a short entry like "Deed" does not match "Indeed".
"""

from __future__ import annotations

import re

from .config import icp, profile

_SUFFIXES = re.compile(
    r"\b(inc|incorporated|llc|l\.l\.c\.|ltd|limited|corp|corporation|co|plc|gmbh|s\.a\.|sa|nv|ag|llp|lp)\b\.?",
    re.IGNORECASE,
)


def normalize_company(name) -> str:
    """Lowercase, strip legal suffixes and punctuation, collapse whitespace."""
    s = _SUFFIXES.sub(" ", str(name or "").lower())
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9& ]+", " ", s)).strip()


def word_match(needle: str, haystack: str) -> bool:
    """True if `needle` appears as whole words in `haystack`."""
    return bool(needle and haystack) and re.search(rf"\b{re.escape(needle)}\b", haystack) is not None


def url_slug(company_url) -> str | None:
    """The LinkedIn company slug from .../company/<slug>."""
    m = re.search(r"/company/([^/?#]+)", str(company_url or "").strip().lower())
    return m.group(1) if m else None


def _hit(entries, company, company_url) -> str | None:
    """Name of the first entry matching this company. Entry: a name, or {name, linkedin: slug}."""
    norm, slug = normalize_company(company), url_slug(company_url)
    for entry in entries:
        name = entry["name"] if isinstance(entry, dict) else entry
        entry_slug = str(entry.get("linkedin") or "").lower() if isinstance(entry, dict) else ""
        entry_slug = url_slug(entry_slug) or entry_slug.strip("/")
        if (slug and entry_slug and slug == entry_slug) or word_match(normalize_company(name), norm):
            return name
    return None


def _clean_industry(s) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", str(s or "").lower())).strip()


def industry_hit(industry, section: str) -> str | None:
    """First icp.industry.<section> entry contained in `industry` as whole words."""
    value = _clean_industry(industry)
    return next((e for e in icp("industry", section) if word_match(_clean_industry(e), value)), None)


def exclusion(company, industry=None, company_url=None) -> tuple[str, str] | None:
    """(kind, matched) if this company can never be a lead: your own company, a watched
    competitor, or anything the profile excludes. Competitors come from `sources`, so their
    staff liking their own posts are not mistaken for prospects."""
    p = profile()
    if _hit([p["seller"]["company"]], company, company_url):
        return "self", p["seller"]["company"]
    for kind, role in (("self", "own"), ("competitor", "competitor")):
        watched = [{"name": s["label"], "linkedin": url_slug(s["url"]) or ""}
                   for s in p.get("sources") or [] if s["role"] == role]
        if name := _hit(watched, company, company_url):
            return kind, name
    if name := _hit(icp("accounts", "exclude"), company, company_url):
        return "excluded_account", name
    if name := industry_hit(industry, "exclude"):
        return "excluded_industry", name
    return None


def tier(company, industry, company_url=None) -> dict:
    """{"tier", "value", "reason", "source"}. `source="default"` means no rule matched, so the
    LLM judge may refine it."""
    value = None if industry in (None, "") else str(industry)
    if name := _hit(icp("accounts", "strategic"), company, company_url):
        return {"tier": "P1", "value": value, "reason": f"Strategic account ({name}) -> P1", "source": "strategic"}
    if name := _hit(icp("accounts", "deprioritize"), company, company_url):
        return {"tier": "P2", "value": value, "reason": f"Deprioritized account ({name}) -> P2",
                "source": "deprioritize"}
    if name := industry_hit(industry, "prime"):
        return {"tier": "P1", "value": value, "reason": f"'{value}' matches prime industry '{name}' -> P1",
                "source": "prime"}
    reason = f"'{value}' is not a prime industry -> P2" if value else "Industry unknown -> P2"
    return {"tier": "P2", "value": value, "reason": reason, "source": "default"}
