"""Deterministic persona check on title + headline, before any LLM.

    pass      -> a strong keyword hit
    fail      -> a vetoed title, or no signal at all
    ambiguous -> only a weak keyword, or no title/headline to read; the judge or a human decides
"""

from __future__ import annotations

from .config import icp, profile
from .industry import word_match


def evaluate(title, headline=None) -> dict:
    title_str = None if title is None else str(title)
    title_text = (title_str or "").lower()
    text = " ".join(str(p) for p in (title, headline) if p).lower().strip()

    def result(decision, reason):
        return {"decision": decision, "pass": {"pass": True, "fail": False}.get(decision),
                "value": title_str, "reason": reason}

    if not text:
        return result("ambiguous", "No title or headline -> needs a judge")

    contexts = (profile()["icp"]["persona"].get("exclude_contexts")) or {}
    contexts = {k.lower(): [c.lower() for c in v] for k, v in contexts.items()}

    def hits(section, where):
        """(valid, cancelled) keywords in `where`. An exclude context cancels any keyword
        that contains its key as a word."""
        valid, cancelled = [], []
        for kw in (k.lower() for k in icp("persona", section)):
            if word_match(kw, where):
                bad = any(word_match(key, kw) and any(word_match(c, where) for c in phrases)
                          for key, phrases in contexts.items())
                (cancelled if bad else valid).append(kw)
        return valid, cancelled

    # A veto is ignored when the TITLE itself is a strong match, so a past role mentioned in the
    # headline cannot veto someone's current job.
    if not hits("strong_keywords", title_text)[0]:
        for bad in icp("persona", "never_titles"):
            if word_match(bad.lower(), title_text or text):
                return result("fail", f"Title matches never-title '{bad}'")

    strong, cancelled_strong = hits("strong_keywords", text)
    if strong:
        return result("pass", f"Persona signal '{strong[0]}'")
    weak, cancelled_weak = hits("weak_keywords", text)
    if weak:
        return result("ambiguous", f"Weak persona signal '{weak[0]}' -> needs a judge")
    if cancelled := cancelled_strong + cancelled_weak:
        return result("fail", f"Keyword '{cancelled[0]}' cancelled by its context")
    return result("fail", "No persona signal in title or headline")
