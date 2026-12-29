"""Citation verifier: trace each firmographic claim to its source record, and check it.

Catches the usual failure of name-based enrichment: the lookup returned a different company,
or a stale headcount. A mismatch behind an IN verdict routes the row to needs_review.
Optional: with no `companies` corpus the classifier behaves as if this were not here.
"""

from __future__ import annotations

import re


def _norm(s) -> str:
    return re.sub(r"[^a-z0-9& ]+", " ", str(s or "").lower()).strip()


def _company_consistent(stated, cited) -> bool:
    """Loose check that the engager's company and the cited record are the same entity."""
    a, b = _norm(stated), _norm(cited)
    if not a or not b:
        return True  # nothing to contradict
    a0, b0 = a.split()[0], b.split()[0]
    return a in b or b in a or a0 == b0


def _key(url) -> str:
    return (url or "").strip().lower().rstrip("/")


def verify(decision: dict, row: dict, companies: dict) -> tuple[list, list]:
    """Return (sources, flags). `companies` maps company_url -> {name, emp, industry, source_url}."""
    sources, flags = [], []
    rec = companies.get(_key(row.get("company_url"))) if companies else None

    size = decision["rules"]["size"]
    if isinstance(size.get("value"), (int, float)) and rec and rec.get("emp") not in (None, ""):
        try:
            ok = int(rec["emp"]) == int(size["value"])
        except (TypeError, ValueError):
            ok = False
        sources.append({"claim": "size", "value": size["value"], "source": rec.get("source_url"),
                        "source_value": rec.get("emp"), "verified": ok})
        if not ok:
            flags.append("citation_mismatch:size")

    ind = decision["rules"]["industry"]
    if ind.get("value") and rec and rec.get("industry"):
        ok = _norm(ind["value"]) == _norm(rec["industry"]) or _norm(ind["value"]) in _norm(rec["industry"])
        sources.append({"claim": "industry", "value": ind["value"], "source": rec.get("source_url"),
                        "source_value": rec.get("industry"), "verified": ok})
        if not ok:
            flags.append("citation_mismatch:industry")

    if rec and rec.get("name") and row.get("company") and not _company_consistent(row["company"], rec["name"]):
        sources.append({"claim": "company_match", "value": row.get("company"),
                        "source": rec.get("source_url"), "source_value": rec.get("name"), "verified": False})
        flags.append("citation_mismatch:company_name")

    return sources, flags


def verification_pass_rate(sources: list) -> float | None:
    """Fraction of checked claims that verified (feeds confidence)."""
    if not sources:
        return None
    return round(sum(1 for s in sources if s["verified"]) / len(sources), 3)


def summary(sources: list) -> str:
    """Compact per-claim status for a sheet column, e.g. 'size:ok;industry:ok'."""
    return ";".join(f"{s['claim']}:{'ok' if s['verified'] else 'MISMATCH'}" for s in sources)
