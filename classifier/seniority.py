"""Seniority signal for a person's title/headline.

Ranks leads; never gates them. A coordinator can still be a match, but a head of department
is worth contacting first.

Heuristic, whole-word, title-first (the headline is marketing fluff and only a fallback).
Levels: exec (1.0) > leader (0.8) > manager (0.6) > ic (0.3) > unknown (0.5, neutral).
"""

from __future__ import annotations

import re

# Checked in order; first hit wins. Word-boundary matched, so "head" != "headcount".
_LEVELS: list[tuple[str, float, tuple[str, ...]]] = [
    ("exec", 1.0, (
        "chief", "ceo", "coo", "cfo", "cmo", "cto", "chro", "ciso", "cxo",
        "c-suite", "president", "founder", "co-founder", "owner",
        "evp", "svp", "vp", "vice president", "managing director", "partner",
    )),
    ("leader", 0.8, (
        "head", "director", "global head", "executive director", "general manager", "chairman",
    )),
    ("manager", 0.6, (
        "manager", "lead", "principal", "program manager", "programme manager",
    )),
    ("ic", 0.3, (
        "associate", "coordinator", "specialist", "analyst", "assistant",
        "intern", "trainee", "fellow", "representative", "officer", "consultant",
    )),
]

_COMPILED = [
    (level, score, re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b"))
    for level, score, words in _LEVELS
]


def score(title: str | None, headline: str | None = None) -> tuple[str, float]:
    """Return (level, score). Prefer the actual title; fall back to the headline."""
    text = (title or "").strip().lower() or (headline or "").strip().lower()
    if not text:
        return "unknown", 0.5
    for level, sc, rx in _COMPILED:
        if rx.search(text):
            return level, sc
    return "unknown", 0.5
