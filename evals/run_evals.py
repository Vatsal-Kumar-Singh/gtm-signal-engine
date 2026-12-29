"""Eval harness: run cases.json through the classifier with the example profile.

    python evals/run_evals.py

Win condition: 100% on the must-pass edge cases. Exit 0 iff every must-pass case
passes; nonzero otherwise. The deterministic rules resolve every must-pass case, so no key is needed.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(*_a, **_k):
        return False

from classifier.config import Config, use_profile
from classifier.decision import classify


def _score(case: dict, actual: dict) -> bool:
    """Pass if `actual` matches the expected outcome OR any acceptable alternative.

    needs_review cases pass on abstention. A case may list `accept` alternatives —
    e.g. an ambiguous persona is handled correctly by abstaining
    without a judge, or by a reasoned call with one.
    """
    for cand in [case["expected"], *case.get("accept", [])]:
        if cand["status"] == "needs_review":
            if actual["status"] == "needs_review":
                return True
        elif (actual["verdict"] == cand["verdict"]
              and actual["priority"] == cand.get("priority")
              and actual["status"] == cand["status"]):
            return True
    return False


def main() -> int:
    load_dotenv(ROOT / ".env")
    use_profile()
    cfg = Config.from_env()

    cases = json.loads((ROOT / "evals" / "cases.json").read_text(encoding="utf-8"))
    results = []
    print(f"judge: {cfg.judge_mode}\n")
    header = f"{'id':<22} {'expected':<18} {'actual':<18} result"
    print(header)
    print("-" * len(header))

    for case in cases:
        actual = classify(dict(case["input"]), cfg)
        passed = _score(case, actual)
        must_pass = case.get("must_pass", False)
        result = "PASS" if passed else "FAIL"

        exp = f"{case['expected']['verdict']}/{case['expected']['priority']}/{case['expected']['status']}"
        act = f"{actual['verdict']}/{actual['priority']}/{actual['status']}"
        tag = " *" if must_pass else ""
        print(f"{case['id']:<22} {exp:<18} {act:<18} {result}{tag}")
        if result == "FAIL":
            print(f"    -> persona: {actual['rules']['persona']['reason']}")
            print(f"       industry: {actual['rules']['industry']['reason']}")

        results.append((case["id"], must_pass, passed))

    must_failed = [i for i, must, ok in results if must and not ok]
    n_must = sum(1 for _, must, _ in results if must)
    print(f"\n{sum(ok for *_, ok in results)}/{len(results)} cases, "
          f"{n_must - len(must_failed)}/{n_must} must-pass (*)")
    if must_failed:
        print(f"[FAIL] must-pass cases failed: {must_failed}")
    return 1 if must_failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
