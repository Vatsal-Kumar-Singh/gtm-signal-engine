"""Run configuration and the active targeting profile.

A profile (profiles/*.yaml) is the single place that says who you sell to. `use_profile()`
loads and validates one; every gate, tier and prompt reads from it. Environment variables
only choose the LLM judge, never the targeting.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml
from jsonschema import Draft7Validator

PKG_DIR = Path(__file__).resolve().parent
ROOT = PKG_DIR.parent
DEFAULT_PROFILE = ROOT / "profiles" / "example.yaml"
PROMPTS_DIR = PKG_DIR / "prompts"
SCHEMA_PATH = PKG_DIR / "schema" / "decision.schema.json"
PROFILE_SCHEMA_PATH = PKG_DIR / "profile.schema.json"
AUDIT_LOG_PATH = ROOT / "audit" / "decisions.jsonl"


class ProfileError(ValueError):
    """The profile file is missing, unreadable or invalid. The message says what to fix."""


@dataclass(frozen=True)
class Config:
    """LLM judge and confidence settings. Build with `Config.from_env()`."""

    # Who decides the ambiguous persona/industry tail.
    #   "off"     -> no LLM; ambiguous rows go to needs_review (default, no key needed)
    #   "gemini"  -> one Gemini call
    #   "council" -> multi-model OpenRouter vote + earned confidence + audit log
    judge_mode: str = "off"
    gemini_model: str = "gemini-2.5-flash-lite"
    gemini_api_key: str | None = None
    openrouter_api_key: str | None = None
    council_models: tuple = ()
    council_min_voters: int = 2          # fewer live voters -> abstain (needs_review)
    council_agreement_threshold: float = 0.6  # winner share below this -> abstain
    council_judge_model: str = ""        # arbitrates a split council; "" disables it
    council_strong_agreement: float = 0.75  # at/above this, trust the vote

    # Confidence weights (sum to 1.0).
    w_data_completeness: float = 0.4
    w_rule_margin: float = 0.3
    w_persona_clarity: float = 0.3
    needs_review_conf_cap: float = 0.4

    # Headcount within this fraction of a size limit is flagged: LinkedIn counts are approximate.
    size_boundary_pct: float = 0.15

    @staticmethod
    def from_env() -> "Config":
        judge_mode = (os.getenv("JUDGE_MODE") or "off").strip().lower()
        if judge_mode not in ("gemini", "council", "off"):
            raise ProfileError(f"JUDGE_MODE must be off, gemini or council, not '{judge_mode}'")
        models = tuple(m.strip() for m in (os.getenv("COUNCIL_MODELS") or "").split(",") if m.strip())
        return Config(
            judge_mode=judge_mode,
            gemini_model=(os.getenv("GEMINI_MODEL") or "gemini-2.5-flash-lite").strip(),
            gemini_api_key=(os.getenv("GEMINI_API_KEY") or "").strip() or None,
            openrouter_api_key=(os.getenv("OPENROUTER_API_KEY") or "").strip() or None,
            council_models=models,
            council_judge_model=(os.getenv("COUNCIL_JUDGE_MODEL") or "gemini").strip(),
        )


# ── targeting profile ────────────────────────────────────────────────────────

_active: dict | None = None


def load_profile(path) -> dict:
    """Read and validate a profile. Raises ProfileError naming the exact field at fault."""
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ProfileError(f"cannot read profile {path}: {exc.strerror}") from exc
    except yaml.YAMLError as exc:
        raise ProfileError(f"{path} is not valid YAML: {exc}") from exc
    schema = json.loads(PROFILE_SCHEMA_PATH.read_text(encoding="utf-8"))
    errors = sorted(Draft7Validator(schema).iter_errors(data), key=lambda e: list(map(str, e.path)))
    if errors:
        where = ".".join(str(p) for p in errors[0].path) or "(top level)"
        raise ProfileError(f"{path}: {where}: {errors[0].message}")
    icp = data["icp"]
    low, high = icp.get("min_employees"), icp.get("max_employees")
    if low is not None and high is not None and low > high:
        raise ProfileError(f"{path}: icp.min_employees ({low}) is above icp.max_employees ({high})")
    return data


def use_profile(path=DEFAULT_PROFILE) -> dict:
    """Load `path` and make it the active profile for this process."""
    global _active
    _active = load_profile(path)
    return _active


def profile() -> dict:
    """The active profile (the example one until `use_profile` is called)."""
    return _active if _active is not None else use_profile()


def icp(section: str, key: str) -> list:
    """List at icp.<section>.<key>, or [] when the profile leaves it out."""
    return (profile()["icp"].get(section) or {}).get(key) or []


def size_limits() -> tuple[int | None, int | None]:
    rules = profile()["icp"]
    return rules.get("min_employees"), rules.get("max_employees")


@lru_cache(maxsize=1)
def _prompt_template() -> str:
    return (PROMPTS_DIR / "classify.md").read_text(encoding="utf-8")


def classify_prompt() -> str:
    """The judge prompt with the seller and targeting filled in; person fields stay as {placeholders}."""
    p = profile()
    bullets = lambda items: "\n".join(f"  - {i}" for i in items) or "  - (none)"
    return (_prompt_template()
            .replace("{seller_company}", p["seller"]["company"])
            .replace("{seller_offer}", p["seller"]["offer"])
            .replace("{seller_buyer}", p["seller"]["buyer"])
            .replace("{persona_signals}", ", ".join(icp("persona", "strong_keywords")))
            .replace("{judge_notes}", bullets(icp("persona", "judge_notes")))
            .replace("{prime_industries}", ", ".join(icp("industry", "prime")) or "(none listed)"))
