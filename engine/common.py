"""What the standalone tools share: the lead CSV format, identity rules, and the opt-out list."""

from __future__ import annotations

import csv
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

import requests

from classifier import seniority
from classifier.config import profile

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"          # gitignored: holds real people
DNC_PATH = DATA_DIR / "do_not_contact.csv"

# Accepted header spellings for each lead field, so exports from other tools load as they are.
ALIASES = {
    "linkedin_url": ["linkedin_url", "linkedin", "profile_url", "linkedin_profile", "person_linkedin_url"],
    "email": ["email", "work_email", "email_address"],
    "name": ["name", "full_name"],
    "first_name": ["first_name", "firstname"],
    "last_name": ["last_name", "lastname"],
    "title": ["title", "job_title", "occupation", "position"],
    "headline": ["headline", "linkedin_headline"],
    "company": ["company", "company_name", "organization"],
    "company_url": ["company_url", "company_linkedin_url"],
    "company_domain": ["company_domain", "domain", "website", "company_website"],
    "industry": ["industry", "company_industry"],
    "emp_count": ["emp_count", "employees", "employee_count", "num_employees", "company_size"],
    "country": ["country", "person_country", "location_country"],
    "source": ["source", "lead_source"],
    "topic": ["topic"],
    "last_comment": ["last_comment"],
    "tech_stack": ["tech_stack", "technologies", "tech"],
    "funding_stage": ["funding_stage", "latest_funding", "last_funding_type"],
    "owner": ["owner"],
    "score": ["score"],
    "why": ["why"],
}
_BLANK = {"", "nan", "none", "null", "n/a", "na", "-", "--"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def clean(value) -> str | None:
    s = re.sub(r"\s+", " ", str(value)).strip() if value is not None else ""
    return None if s.lower() in _BLANK else s


def profile_identity(url) -> tuple[str | None, str | None]:
    """(member_id, normalized_url) from a LinkedIn person URL.

    LinkedIn hands out two URL forms for one person: a readable /in/jane-doe and an opaque
    /in/ACoAA... member id. The opaque one is an id, not a second person.
    """
    m = re.search(r"linkedin\.com/in/([^/?#\s]+)", str(url or ""), re.IGNORECASE)
    if not m:
        return None, None
    slug = unquote(m.group(1))
    if re.match(r"AC[ow]AA", slug):              # member ids are case-sensitive
        return slug, None
    return None, f"linkedin.com/in/{slug.lower()}"


def fit_score(obj: dict, lead: dict) -> float:
    """0-1: seniority, industry tier, and how certain the classification is."""
    return (0.45 * seniority.score(lead.get("title"), lead.get("headline"))[1]
            + 0.30 * (1.0 if obj["priority"] == 1 else 0.6) + 0.25 * obj["confidence"])


def settings(section: str, defaults: dict) -> dict:
    """One tool's section of the active profile, over its defaults."""
    return {**defaults, **(profile().get(section) or {})}


def load_env() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass


def lead_key(lead: dict) -> str | None:
    """Stable key for a lead: LinkedIn identity first, then email."""
    member, url = profile_identity(lead.get("linkedin_url"))
    return url or member or (lead.get("email") or "").strip().lower() or None


# ── email and Slack ──────────────────────────────────────────────────────────

_EMAIL = re.compile(r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+(\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*@([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}")
FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "yahoo.co.in", "hotmail.com", "outlook.com",
             "live.com", "msn.com", "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com", "gmx.com",
             "mail.com", "zoho.com", "rediffmail.com", "yandex.com", "qq.com", "163.com"}
DISPOSABLE = {"mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com", "temp-mail.org",
              "yopmail.com", "trashmail.com", "sharklasers.com", "getnada.com", "throwawaymail.com"}
SHARED = {"info", "sales", "contact", "hello", "admin", "support", "office", "team", "marketing", "noreply", "no-reply"}


def check_email(value) -> tuple[str | None, str | None]:
    """(usable email, note). Checks form only: it cannot tell whether the mailbox exists."""
    email = (value or "").strip().lower().removeprefix("mailto:")
    if not email:
        return None, None
    local, _, domain = email.partition("@")
    if len(email) > 254 or not _EMAIL.fullmatch(email):
        return None, "invalid email dropped"
    if domain in DISPOSABLE:
        return None, "disposable email dropped"
    if domain in FREE_MAIL:
        return email, "personal email"
    return email, "shared mailbox" if local in SHARED else None


def slack_escape(value) -> str:
    """Names and replies are written by strangers: stop them from pinging a whole channel."""
    return str(value or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def post_slack(webhook: str, text: str, post=requests.post) -> str | None:
    """Post one message. Returns what went wrong, or None."""
    try:
        resp = post(webhook, json={"text": text}, timeout=30)
    except requests.RequestException as exc:              # the exception text contains the secret URL
        return f"Slack did not answer ({type(exc).__name__})"
    return None if resp.status_code == 200 else f"Slack refused the message (HTTP {resp.status_code})"


# ── CSV ──────────────────────────────────────────────────────────────────────

def read_leads(path) -> list[dict]:
    """Read a CSV into lead dicts with canonical field names. Unknown columns are ignored."""
    with Path(path).open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        headers = {re.sub(r"[\s\-]+", "_", h.strip().lower()): h for h in reader.fieldnames or [] if h}
        columns = {field: headers[a] for field, names in ALIASES.items()
                   for a in reversed(names) if a in headers}
        if "linkedin_url" not in columns and "email" not in columns:
            raise ValueError(f"{path}: needs a linkedin_url or email column; found {list(headers) or 'none'}")
        leads = []
        for raw in reader:
            lead = {f: clean(unguard(raw.get(col))) for f, col in columns.items()}
            if not lead.get("name"):
                lead["name"] = " ".join(p for p in (lead.get("first_name"), lead.get("last_name")) if p) or None
            leads.append(lead)
        return leads


def guard(value):
    """Stop spreadsheet formula injection: names and comments are written by strangers."""
    s = "" if value is None else str(value)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def unguard(value):
    return value[1:] if isinstance(value, str) and re.match(r"'[=+\-@\t\r]", value) else value


def write_csv(path, columns: list[str], rows: list[dict]) -> None:
    """Write via a temp file, so a crash never leaves a half-written list behind."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8-sig") as fh:     # the marker makes Excel read accents correctly
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows({c: guard(r.get(c)) for c in columns} for r in rows)
    os.replace(tmp, path)


def open_db(path, schema: str) -> sqlite3.Connection:
    """Open a tool's own state file, creating its tables on first use."""
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path))
    db.row_factory = sqlite3.Row
    db.executescript("PRAGMA foreign_keys=ON;" + schema)
    return db


# ── do not contact ───────────────────────────────────────────────────────────

class DoNotContact:
    """The one list every tool honours. A plain CSV (value, reason, added_at), so you can edit it.
    `value` is an email, a LinkedIn profile URL, or a whole domain such as example.com."""

    def __init__(self, path=None):
        self.path = Path(path or DNC_PATH)
        self.values: dict[str, str] = {}
        if self.path.exists():
            with self.path.open(newline="", encoding="utf-8-sig") as fh:
                for row in csv.DictReader(fh):
                    if key := self._norm(row.get("value")):
                        self.values[key] = row.get("reason") or "listed"

    @staticmethod
    def _norm(value) -> str:
        member, url = profile_identity(value)
        return url or member or str(value or "").strip().lower().removeprefix("@")

    def reason(self, lead: dict) -> str | None:
        """Why this lead must not be contacted, or None."""
        email = (lead.get("email") or "").strip().lower()
        keys = [self._norm(lead.get("linkedin_url")), lead.get("member_id") or "", email, email.partition("@")[2],
                (lead.get("company_domain") or "").strip().lower()]
        return next((self.values[k] for k in keys if k and k in self.values), None)

    def add(self, lead: dict, reason: str) -> None:
        """Opt a person out on every address we know for them. Written to disk immediately."""
        new = {self._norm(v) for v in (lead.get("linkedin_url"), lead.get("member_id"), lead.get("email")) if v}
        new = {v for v in new if v and v not in self.values}
        if not new:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not self.path.exists()
        with self.path.open("a", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            if fresh:
                writer.writerow(["value", "reason", "added_at"])
            for value in sorted(new):
                writer.writerow([value, reason, utcnow().isoformat(timespec="seconds")])
                self.values[value] = reason
