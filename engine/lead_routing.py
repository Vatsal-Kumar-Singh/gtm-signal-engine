"""Merge lead lists, score each person against your profile, and route them.

    python -m engine.lead_routing demo
    python -m engine.lead_routing route --in paid_ads=ads.csv --in clay=clay.csv
    python -m engine.lead_routing route --in clay=clay.csv --hubspot --slack   # writes to HubSpot, posts to Slack

Routes: qualified, nurture, retry_enrichment (data is missing), review (a human decides), disqualified.
Without --hubspot or --slack nothing leaves this machine.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from collections import Counter
from pathlib import Path

import requests

from classifier.config import DEFAULT_PROFILE, Config, ProfileError, use_profile
from classifier.decision import classify
from classifier.gates import canonical_country, to_int
from classifier.industry import normalize_company

from . import common
from .common import FREE_MAIL, check_email, fit_score, post_slack, settings, slack_escape
from .hubspot import HubSpot, HubSpotError

ROUTES = ("qualified", "nurture", "retry_enrichment", "review", "disqualified")
COLUMNS = ["score", "name", "title", "company", "why", "owner", "email", "linkedin_url", "source", "topic",
           "last_comment", "notes", "priority", "first_name", "last_name", "headline", "industry", "emp_count",
           "country", "company_domain", "company_url", "tech_stack", "funding_stage"]
DEFAULTS = {
    "qualified_at": 65, "weights": {"fit": 60, "intent": 25, "tech": 10, "funding": 5}, "tech_stack": [],
    "funding_stages": [], "source_intent": {}, "max_enrichment_tries": 3, "owners": [],
}
HUBSPOT_DEFAULTS = {"custom_properties": {},
                    "new_contact_stage": {"qualified": "marketingqualifiedlead", "nurture": "lead"}}
HUBSPOT_FIELDS = {"email": "email", "first_name": "firstname", "last_name": "lastname", "title": "jobtitle",
                  "company": "company", "country": "country"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS people (           -- one row per identity (email, profile URL or member id)
  identity TEXT PRIMARY KEY, tries INTEGER NOT NULL DEFAULT 0, last_try TEXT, alerted_at TEXT);
CREATE TABLE IF NOT EXISTS accounts (company TEXT PRIMARY KEY, owner TEXT, hubspot_id TEXT);
"""

# ── cleaning ─────────────────────────────────────────────────────────────────

def clean_domain(value) -> str | None:
    host = re.sub(r"^[a-z]+://", "", (value or "").strip().lower()).split("/")[0].split(":")[0].removeprefix("www.")
    return host if "." in host and host not in FREE_MAIL | {"linkedin.com"} else None


def normalize(lead: dict, label: str) -> dict:
    lead = dict(lead)
    lead["email"], note = check_email(lead.get("email"))
    lead["notes"] = [note] if note else []
    lead["member_id"], url = common.profile_identity(lead.get("linkedin_url"))
    lead["linkedin_url"] = f"https://www.{url}" if url else None
    lead["company_domain"] = clean_domain(lead.get("company_domain")) or clean_domain(
        (lead["email"] or "").partition("@")[2])
    if lead.get("name") and not lead.get("first_name"):
        first, _, last = lead["name"].partition(" ")
        lead["first_name"], lead["last_name"] = first, last or None
    lead["source"] = lead.get("source") or label
    lead["labels"], lead["engagement"] = {label}, _number(lead.pop("score", None))
    lead["conflict"] = False
    return lead


def _number(value) -> float | None:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    return min(n, 100) / 100 if n >= 0 else None      # NaN fails the comparison


def merge(leads: list[dict]) -> list[dict]:
    """One record per person, matched on LinkedIn profile or email. The first file listed wins a disagreement.

    An email shared by two different LinkedIn profiles is a conflict: both are kept and sent to review.
    """
    people, index, folded = [], {}, set()       # index: identity -> people holding it

    def clash(a, b):
        return any(a[k] and b[k] and a[k] != b[k] for k in ("linkedin_url", "member_id"))

    for lead in leads:
        base = None
        near = {id(p): p for i in _identities(lead) for p in index.get(i, []) if id(p) not in folded}
        for p in near.values():
            if clash(base or lead, p):
                p["conflict"] = True
                (base or lead)["conflict"] = True
            elif base is None:
                base = p
            else:                                        # this row shows two records are one person
                _fold(base, p)
                folded.add(id(p))
        if base is None or clash(base, lead):
            if base is not None:
                base["conflict"] = lead["conflict"] = True
            base = lead
            people.append(lead)
        else:
            _fold(base, lead)
        for i in _identities(base):
            index.setdefault(i, []).append(base)
    people = [p for p in people if id(p) not in folded]
    by_name = {}
    for p in people:
        if p.get("name") and p.get("company"):
            by_name.setdefault((p["name"].lower(), normalize_company(p["company"])), []).append(p)
    for same in by_name.values():
        for p in same if len(same) > 1 else []:
            p["notes"].append("possible duplicate: same name and company")
    return people


def _fold(into: dict, other: dict) -> None:
    if into["email"] and other["email"] and into["email"] != other["email"]:
        into["notes"].append(f"also seen with {other['email']}")
        if "personal email" in into["notes"] and "personal email" not in other["notes"]:
            into["email"], into["notes"] = other["email"], [n for n in into["notes"] if n != "personal email"
                                                            and not n.startswith("also seen with")]
    into["source"] = "; ".join(dict.fromkeys(into["source"].split("; ") + other["source"].split("; ")))
    into["labels"] |= other["labels"]
    into["notes"] += [n for n in other["notes"] if n not in into["notes"] and n != "personal email"]
    into["conflict"] |= other["conflict"]
    into["engagement"] = max((v for v in (into["engagement"], other["engagement"]) if v is not None), default=None)
    for key, value in other.items():
        if into.get(key) is None:
            into[key] = value


# ── scoring and routing ──────────────────────────────────────────────────────

def score(lead: dict, obj: dict, cfg: dict) -> tuple[int, str]:
    """0-100 over the signals we have. A signal with no data is left out, not counted against the lead."""
    parts = {"fit": (fit_score(obj, lead), f"fit {fit_score(obj, lead):.0%}")}
    intent = max((v for v in [lead["engagement"], *(cfg["source_intent"].get(x) for x in lead["labels"])]
                  if v is not None), default=None)
    if intent is not None:
        parts["intent"] = (intent, f"intent {intent:.0%}")
    if cfg["tech_stack"] and lead.get("tech_stack"):
        theirs = {t.strip().lower() for t in re.split(r"[,;|]", lead["tech_stack"])}
        shared = [t for t in cfg["tech_stack"] if t.lower() in theirs]
        parts["tech"] = (bool(shared), "uses " + ", ".join(shared) if shared else "none of your target tools")
    if cfg["funding_stages"] and lead.get("funding_stage"):
        good = lead["funding_stage"].lower() in {f.lower() for f in cfg["funding_stages"]}
        parts["funding"] = (good, f"funding: {lead['funding_stage']}")
    weights = {**DEFAULTS["weights"], **cfg["weights"]}
    total = sum(weights[k] for k in parts)
    return (round(100 * sum(weights[k] * v for k, (v, _) in parts.items()) / total),
            "; ".join(text for _, text in parts.values()))


def _missing(lead: dict, obj: dict) -> list[str]:
    gaps = []
    if not (lead["email"] or lead["linkedin_url"] or lead["member_id"]):
        gaps.append("email or LinkedIn profile")
    if not (lead.get("title") or lead.get("headline")):
        gaps.append("job title")
    if obj["rules"]["size"]["pass"] is None:
        gaps.append("headcount")
    if obj["rules"]["geo"]["pass"] is None:
        gaps.append("country")
    return gaps


def _identities(lead: dict) -> list[str]:
    return [lead[k] for k in ("linkedin_url", "member_id", "email") if lead[k]]


def _state(db, lead: dict) -> dict:
    ids = _identities(lead)
    rows = db.execute(f"SELECT * FROM people WHERE identity IN ({','.join('?' * len(ids))})", ids).fetchall()
    return {"tries": max((r["tries"] for r in rows), default=0),
            "last_try": max((r["last_try"] for r in rows if r["last_try"]), default=None),
            "alerted_at": next((r["alerted_at"] for r in rows if r["alerted_at"]), None)}


def _save(db, lead: dict, state: dict) -> None:
    db.executemany("INSERT OR REPLACE INTO people (identity, tries, last_try, alerted_at) VALUES (?, ?, ?, ?)",
                   [(i, state["tries"], state["last_try"], state["alerted_at"]) for i in _identities(lead)])
    db.commit()


def _account(lead: dict) -> str | None:
    return lead["company_domain"] or (normalize_company(lead["company"]) if lead.get("company") else None)


def assign_owner(db, lead: dict, owners: list[dict]) -> str | None:
    """Everyone at one company gets the same owner; new companies go to whoever has fewest."""
    account, names = _account(lead), [o["name"] for o in owners]
    if not owners or not account:
        return None
    row = db.execute("SELECT owner FROM accounts WHERE company = ?", (account,)).fetchone()
    if row and row["owner"] in names:
        return row["owner"]
    country = canonical_country(lead.get("country") or "")
    local = [o["name"] for o in owners if country in {canonical_country(c) for c in o.get("countries", [])}]
    pool = local or [o["name"] for o in owners if not o.get("countries")]
    if not pool:
        return None
    load = Counter(r["owner"] for r in db.execute("SELECT owner FROM accounts WHERE owner IS NOT NULL"))
    owner = min(pool, key=lambda n: (load[n], names.index(n)))
    db.execute("INSERT INTO accounts (company, owner) VALUES (?, ?) "
               "ON CONFLICT(company) DO UPDATE SET owner = excluded.owner", (account, owner))
    db.commit()
    return owner


def route(db, leads: list[dict], judge: Config, dnc: common.DoNotContact, today: str) -> tuple[dict, Counter]:
    """({route: leads}, counts). `leads` are normalized."""
    cfg, routed, counts = settings("routing", DEFAULTS), {r: [] for r in ROUTES}, Counter(rows_read=len(leads))
    people = merge(leads)
    counts["duplicates_merged"] = len(leads) - len(people)
    for lead in people:
        if dnc.reason(lead):
            counts["do_not_contact"] += 1
            continue
        obj = classify(lead, judge)
        lead["priority"] = obj["priority"]
        lead["score"], lead["why"] = score(lead, obj, cfg)
        gaps = _missing(lead, obj)
        if not _identities(lead) and not (lead.get("name") and lead.get("company")):
            where, lead["why"] = "disqualified", "nothing here identifies a person"
        elif obj["verdict"] == "OUT" and obj["status"] == "decided":
            where = "disqualified"
            lead["why"] = _why_out(obj)
        elif lead["conflict"]:
            where, lead["why"] = "review", "two different LinkedIn profiles share this email"
        elif gaps:
            state = _state(db, lead)
            if state["last_try"] != today:                # re-running the same day is not another try
                state |= {"tries": state["tries"] + 1, "last_try": today}
                _save(db, lead, state)
            where = "retry_enrichment" if state["tries"] <= cfg["max_enrichment_tries"] else "review"
            lead["why"] = "missing: " + ", ".join(gaps)
            if where == "review":
                lead["why"] += f" after {cfg['max_enrichment_tries']} tries"
        elif obj["status"] == "needs_review":
            where = "review"
            confirm = any(f.startswith("confirm_industry") for f in obj["flags"])
            lead["why"] = (f"confirm industry: {lead.get('industry')}" if confirm
                           else f"unclear job title: {lead.get('title') or lead.get('headline')}")
        else:
            where = "qualified" if lead["score"] >= cfg["qualified_at"] else "nurture"
            lead["owner"] = assign_owner(db, lead, cfg["owners"])
        lead["linkedin_url"] = lead["linkedin_url"] or (
            f"https://www.linkedin.com/in/{lead['member_id']}" if lead["member_id"] else None)
        lead["emp_count"] = to_int(lead.get("emp_count"))
        routed[where].append(lead)
    for where, rows in routed.items():
        rows.sort(key=lambda r: (-r["score"], r.get("name") or ""))
        counts[where] = len(rows)
    return routed, counts


def _why_out(obj: dict) -> str:
    rules = obj["rules"]
    failed = [rules[k]["reason"] for k in ("size", "geo", "persona") if rules[k]["pass"] is False]
    return "; ".join(failed) if failed else rules["industry"]["reason"]


# ── HubSpot and Slack (only when asked) ──────────────────────────────────────

def sync_hubspot(db, client: HubSpot, routed: dict) -> dict:
    """Create or complete contacts and companies. Never overwrites a value a person put in HubSpot,
    except the custom properties you mapped, which belong to this tool."""
    cfg = settings("hubspot", HUBSPOT_DEFAULTS)
    owner_ids = {o["name"]: o.get("hubspot_owner_id") for o in settings("routing", DEFAULTS)["owners"]}
    leads = [(where, x) for where in ("qualified", "nurture") for x in routed[where]]
    out = {"created": 0, "updated": 0, "unchanged": 0, "opted_out": [], "problems": [],
           "no_email": sum(1 for _, x in leads if not x["email"])}
    leads = [(where, x) for where, x in leads if x["email"]]
    if not leads:
        return out
    wanted = [*HUBSPOT_FIELDS.values(), "hubspot_owner_id", "hs_email_optout", *cfg["custom_properties"].values()]
    try:
        existing = client.contacts_by_email([x["email"] for _, x in leads], wanted)
    except HubSpotError as exc:
        out["problems"].append(f"contact lookup failed, nothing written: {exc}")
        return out
    for where, x in leads:
        have = existing.get(x["email"])
        if have and str(have["properties"].get("hs_email_optout")).lower() == "true":
            out["opted_out"].append(x)
    leads = [(where, x) for where, x in leads if not any(x is o for o in out["opted_out"])]
    companies = _companies(db, client, [x for _, x in leads], out)

    for where, x in leads:
        have = existing.get(x["email"])
        now = have["properties"] if have else {}
        props = {theirs: str(x[ours]) for ours, theirs in HUBSPOT_FIELDS.items() if x.get(ours) and not now.get(theirs)}
        if owner_ids.get(x.get("owner")) and not now.get("hubspot_owner_id"):
            props["hubspot_owner_id"] = owner_ids[x["owner"]]
        for ours, theirs in cfg["custom_properties"].items():
            value = where if ours == "route" else x.get(ours)
            if value is not None and str(value) != (now.get(theirs) or ""):
                props[theirs] = str(value)
        if not have and cfg["new_contact_stage"].get(where):
            props["lifecyclestage"] = cfg["new_contact_stage"][where]
        try:
            if have:
                contact = have["id"]
                if props:
                    client.update_contact(contact, props)
                out["updated" if props else "unchanged"] += 1
            else:
                contact = client.create("contacts", props)
                out["created"] += 1
            if companies.get(x["company_domain"]):
                client.link(contact, companies[x["company_domain"]])
        except HubSpotError as exc:
            out["problems"].append(f"{x.get('name') or 'a lead'}: {exc}")
    return out


def _companies(db, client: HubSpot, leads: list[dict], out: dict) -> dict[str, str]:
    """{domain: HubSpot company id}, creating the missing ones. Ids are remembered because HubSpot's
    search lags behind new records, and a quick second run would otherwise create duplicates."""
    named = {x["company_domain"]: x.get("company") for x in leads if x["company_domain"]}
    known = {r["company"]: r["hubspot_id"] for r in db.execute("SELECT * FROM accounts WHERE hubspot_id IS NOT NULL")
             if r["company"] in named}
    unknown = [d for d in named if d not in known]
    try:
        found = client.companies_by_domain(unknown) if unknown else {}
        for domain in unknown:
            known[domain] = found.get(domain) or client.create(
                "companies", {"domain": domain, **({"name": named[domain]} if named[domain] else {})})
            db.execute("INSERT INTO accounts (company, hubspot_id) VALUES (?, ?) "
                       "ON CONFLICT(company) DO UPDATE SET hubspot_id = excluded.hubspot_id", (domain, known[domain]))
            db.commit()
    except HubSpotError as exc:
        out["problems"].append(f"companies: {exc}")
    return known


def alert_slack(db, webhook: str, qualified: list[dict], now: str, post=requests.post) -> tuple[int, str | None]:
    """One message listing newly qualified leads. (how many, problem). Each person is announced once."""
    fresh = [(x, _state(db, x)) for x in qualified]
    fresh = [(x, s) for x, s in fresh if not s["alerted_at"]]
    if not fresh:
        return 0, None
    lines = [f"*{len(fresh)} new qualified lead{'s' if len(fresh) > 1 else ''}*"]
    for x, _ in fresh[:20]:
        lines.append(f"• *{slack_escape(x.get('name') or x['email'])}* ({x['score']}), {slack_escape(x.get('title'))} at {slack_escape(x.get('company'))}"
                     f"{', for ' + slack_escape(x['owner']) if x.get('owner') else ''}\n   {slack_escape(x['why'])} {slack_escape(x['linkedin_url'])}")
    if len(fresh) > 20:
        lines.append(f"…and {len(fresh) - 20} more in the qualified list")
    if problem := post_slack(webhook, "\n".join(lines), post):
        return 0, problem
    for x, state in fresh:
        _save(db, x, {**state, "alerted_at": now})
    return len(fresh), None


# ── command line ─────────────────────────────────────────────────────────────

def load(specs: list[str]) -> list[dict]:
    leads = []
    for spec in specs:
        label, eq, path = spec.partition("=")
        path = path if eq else spec
        leads += [normalize(x, label if eq else Path(path).stem) for x in common.read_leads(path)]
    return leads


def _show(routed: dict) -> None:
    for where, rows in routed.items():
        print(f"\n{where} ({len(rows)})")
        for x in rows[:10]:
            owner = f"  -> {x['owner']}" if x.get("owner") else ""
            print(f"  {x['score']:>3}  {x.get('name') or x['email']}, {x.get('title') or '?'} at {x.get('company') or '?'}{owner}")
            print(f"       {x['why']}{'  [' + '; '.join(x['notes']) + ']' if x['notes'] else ''}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="engine.lead_routing", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo", help="run on made-up data")
    p = sub.add_parser("route", help="merge, score and route lead files")
    p.add_argument("--in", dest="inputs", action="append", required=True, metavar="[LABEL=]FILE",
                   help="a lead CSV; repeat for more, most trusted first")
    p.add_argument("--profile", default=str(DEFAULT_PROFILE))
    p.add_argument("--db", default=str(common.DATA_DIR / "lead_routing.db"))
    p.add_argument("--out-dir", default=str(common.DATA_DIR / "routed"))
    p.add_argument("--hubspot", action="store_true", help="create and complete contacts and companies in HubSpot")
    p.add_argument("--slack", action="store_true", help="post newly qualified leads to Slack")
    args = ap.parse_args(argv)
    today = common.utcnow().date().isoformat()

    if args.cmd == "demo":
        use_profile(DEFAULT_PROFILE)
        examples = common.ROOT / "examples"
        leads = load([f"clay={examples / 'lead_routing_clay.csv'}", f"paid_ads={examples / 'lead_routing_ads.csv'}"])
        routed, counts = route(common.open_db(":memory:", SCHEMA), leads, Config(), common.DoNotContact(os.devnull), today)
        print(dict(counts))
        _show(routed)
        return 0

    common.load_env()
    try:
        use_profile(args.profile)
        judge = Config.from_env()
        leads = load(args.inputs)
    except (ProfileError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    token, webhook = os.getenv("HUBSPOT_TOKEN"), os.getenv("SLACK_WEBHOOK_URL")
    if (args.hubspot and not token) or (args.slack and not webhook):
        print("error: set HUBSPOT_TOKEN for --hubspot and SLACK_WEBHOOK_URL for --slack in .env", file=sys.stderr)
        return 2

    db, dnc, problems = common.open_db(args.db, SCHEMA), common.DoNotContact(), []
    routed, counts = route(db, leads, judge, dnc, today)
    if args.hubspot:
        result = sync_hubspot(db, HubSpot(token), routed)
        problems += [f"HubSpot: {x}" for x in result.pop("problems")]
        for x in result["opted_out"]:                     # they unsubscribed there, so every tool leaves them alone
            dnc.add(x, "opted out in HubSpot")
        for where in routed:
            routed[where] = [x for x in routed[where] if not any(x is o for o in result["opted_out"])]
        print("HubSpot:", {**result, "opted_out": len(result["opted_out"])})
    for where in ROUTES:
        rows = [{**x, "notes": "; ".join(x["notes"])} for x in routed[where]]
        common.write_csv(Path(args.out_dir) / f"{where}.csv", COLUMNS, rows)
    print(dict(counts))
    _show(routed)
    print(f"\nwrote {args.out_dir}")
    if args.slack:
        sent, problem = alert_slack(db, webhook, routed["qualified"], today)
        print(f"Slack: {sent} new qualified leads announced")
        problems += [problem] if problem else []
    for problem in problems:
        print(f"  ! {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
