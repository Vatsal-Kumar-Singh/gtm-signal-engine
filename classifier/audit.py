"""Tamper-evident decision log for escalated (LLM-judged) classifications.

Append-only, hash-chained JSONL — adapted from the aonxi-llm-council audit chain.
Each entry stores a SHA-256 of itself and the previous entry's hash, so editing or
deleting any past decision breaks the chain and is detectable. This is the backbone
for human-in-the-loop review: every profile the council judged (especially the
abstentions routed to a human) lands here with the full per-model vote and provenance.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from .config import AUDIT_LOG_PATH

SEED_HASH = "0" * 64


def _hash_entry(entry: dict) -> str:
    return hashlib.sha256(json.dumps(entry, sort_keys=True).encode("utf-8")).hexdigest()


def _last_hash(log_path: Path) -> str:
    if not log_path.exists():
        return SEED_HASH
    lines = [ln for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return json.loads(lines[-1])["entry_hash"] if lines else SEED_HASH


def append_entry(payload: dict, event_type: str = "council_decision", log_path: Path | None = None) -> str:
    """Append a hash-chained entry; return its entry_hash (use as an audit_ref)."""
    log_path = log_path or AUDIT_LOG_PATH
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event_type": event_type,
        "payload": payload,
        "previous_hash": _last_hash(log_path),
    }
    entry["entry_hash"] = _hash_entry(entry)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")
    return entry["entry_hash"]


def verify_chain(log_path: Path | None = None) -> tuple[bool, list[str]]:
    """Recompute every hash and check the chain. Returns (ok, problems)."""
    log_path = log_path or AUDIT_LOG_PATH
    if not log_path.exists():
        return True, []
    problems, previous, n = [], SEED_HASH, 0
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        n += 1
        entry = json.loads(line)
        body = {k: v for k, v in entry.items() if k != "entry_hash"}
        if entry.get("entry_hash") != _hash_entry(body):
            problems.append(f"entry {n}: entry_hash mismatch (tampered)")
        if entry.get("previous_hash") != previous:
            problems.append(f"entry {n}: previous_hash does not chain")
        previous = entry.get("entry_hash")
    return len(problems) == 0, problems
