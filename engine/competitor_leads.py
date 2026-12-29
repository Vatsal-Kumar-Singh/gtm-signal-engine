"""Find leads among the people engaging with competitors' and creators' LinkedIn posts.

    python -m engine.competitor_leads demo                      # made-up data, no keys, no cost
    python -m engine.competitor_leads capture --dry-run         # what it would scrape, and the most it could cost
    python -m engine.competitor_leads capture                   # needs APIFY_TOKEN; spends Apify credit
    python -m engine.competitor_leads leads --out data/leads.csv

`capture` scrapes only posts with new activity since last time and stops at capture.max_cost_usd.
`leads` ranks everyone seen so far, and can run as often as you like for free.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone

from classifier import persona
from classifier.config import DEFAULT_PROFILE, Config, ProfileError, profile, use_profile
from classifier.decision import classify
from classifier.gates import geo_gate
from classifier.industry import exclusion, url_slug

from . import common
from .apify import Apify
from .common import fit_score, settings

POSTS = "harvestapi~linkedin-company-posts"        # accepts company and person URLs
COMMENTS = "harvestapi~linkedin-post-comments"
REACTIONS = "harvestapi~linkedin-post-reactions"
COMPANIES = "harvestapi~linkedin-company"

# Rough list prices, used only to plan a run. Apify enforces the real ceiling.
USD_PER_POST, USD_PER_ENGAGER, USD_PER_COMPANY = 0.002, 0.004, 0.004
COMPANY_TTL_DAYS = 30

CAPTURE_DEFAULTS = {
    "lookback_days": 30, "max_posts_per_source": 25, "min_comments": 0, "topic_keywords": [],
    "max_comments_per_post": 100, "max_reactions_per_post": 0, "max_cost_usd": 1.0,
}
SCORING_DEFAULTS = {
    "half_life_days": 14, "weights": {"comment": 1.0, "repost": 0.9, "reaction": 0.3},
    "buying_phrases": [], "fit_share": 0.6,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    id TEXT PRIMARY KEY, url TEXT, source TEXT, topic TEXT, text TEXT, posted_at TEXT,
    comments INTEGER, reactions INTEGER,
    scraped_comments INTEGER, scraped_reactions INTEGER);   -- counts at the last complete scrape
CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY, member_id TEXT UNIQUE, url TEXT UNIQUE, name TEXT, title TEXT, headline TEXT,
    company TEXT, company_url TEXT, country TEXT, first_seen TEXT, delivered_at TEXT);
CREATE TABLE IF NOT EXISTS engagements (
    person_id INTEGER NOT NULL REFERENCES people(id), kind TEXT, post_id TEXT, comment TEXT,
    occurred_at TEXT, seen_at TEXT, UNIQUE (person_id, kind, post_id, comment));
CREATE TABLE IF NOT EXISTS companies (
    slug TEXT PRIMARY KEY, name TEXT, emp INTEGER, industry TEXT, website TEXT, url TEXT, fetched_at TEXT);
"""

LEAD_COLUMNS = ["rank", "score", "name", "title", "company", "why", "topic", "last_comment", "last_post_url",
                "linkedin_url", "priority", "engagements", "last_engaged_at", "source", "headline", "industry",
                "emp_count", "country", "company_url", "company_domain", "confidence", "flags"]
REVIEW_COLUMNS = ["reason"] + LEAD_COLUMNS[1:]


# ── reading Apify's shapes ───────────────────────────────────────────────────

def _iso(value) -> str | None:
    """ISO UTC from an ISO string or an epoch-milliseconds number."""
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat()
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).isoformat()
    except (ValueError, OSError, OverflowError):
        return None


def _post_id(item: dict) -> str | None:
    if value := item.get("postId"):
        return str(value)
    m = re.search(r"(?:activity|ugcPost|share)[-:](\d{10,})", str(item.get("postUrl") or item.get("linkedinUrl") or ""))
    return m.group(1) if m else None


def _person(item: dict) -> dict:
    a = item.get("actor") or item
    job = next((j for key in ("currentPosition", "experience") for j in (a.get(key) or [])
                if isinstance(j, dict) and j.get("companyName")), {})
    member, url = common.profile_identity(a.get("linkedinUrl"))
    if not member and re.match(r"AC[ow]AA", str(a.get("id") or "")):
        member = a["id"]
    name = a.get("name") or " ".join(p for p in (a.get("firstName"), a.get("lastName")) if p)
    return {
        "member_id": member, "url": url, "name": common.clean(name),
        "title": common.clean(job.get("position")),
        "headline": common.clean(a.get("headline") or a.get("position")),
        "company": common.clean(job.get("companyName")),
        "company_url": common.clean(job.get("companyLinkedinUrl")),
        "country": common.clean(((a.get("location") or {}).get("parsed") or {}).get("country")),
    }


# ── storage ──────────────────────────────────────────────────────────────────

_PERSON_FIELDS = ("name", "title", "headline", "company", "company_url", "country")


def save_person(db, person: dict, now: datetime) -> int | None:
    """Insert or update a person and return their id. Two rows that turn out to be one person
    (seen once by URL, once by member id) are merged. None if there is nothing to identify them by."""
    ids = [r["id"] for r in db.execute(
        "SELECT id FROM people WHERE member_id = ? OR url = ? ORDER BY id", (person["member_id"], person["url"]))]
    if not person["member_id"] and not person["url"]:
        return None
    if not ids:
        cols = ("member_id", "url", *_PERSON_FIELDS)
        return db.execute(
            f"INSERT INTO people ({','.join(cols)}, first_seen) VALUES ({','.join('?' * len(cols))}, ?)",
            [person[c] for c in cols] + [now.isoformat()]).lastrowid
    keep = ids[0]
    for dup in ids[1:]:
        old = db.execute("SELECT * FROM people WHERE id = ?", (dup,)).fetchone()
        db.execute("UPDATE OR IGNORE engagements SET person_id = ? WHERE person_id = ?", (keep, dup))
        db.execute("DELETE FROM engagements WHERE person_id = ?", (dup,))
        db.execute("DELETE FROM people WHERE id = ?", (dup,))
        db.execute("UPDATE people SET delivered_at = COALESCE(delivered_at, ?), member_id = COALESCE(member_id, ?), "
                   "url = COALESCE(url, ?), " + ", ".join(f"{f} = COALESCE({f}, ?)" for f in _PERSON_FIELDS) +
                   " WHERE id = ?", [old["delivered_at"], old["member_id"], old["url"],
                                     *(old[f] for f in _PERSON_FIELDS), keep])
    # Newer non-empty values win: people change jobs.
    db.execute("UPDATE people SET member_id = COALESCE(member_id, ?), url = COALESCE(url, ?), " +
               ", ".join(f"{f} = COALESCE(?, {f})" for f in _PERSON_FIELDS) + " WHERE id = ?",
               [person["member_id"], person["url"], *(person[f] for f in _PERSON_FIELDS), keep])
    return keep


def _save_engagements(db, items: list, kind: str, now: datetime) -> tuple[int, int]:
    """(new engagements, items that could not be tied to a person and a known post)."""
    new = skipped = 0
    for item in items:
        post = db.execute("SELECT * FROM posts WHERE id = ?", (_post_id(item),)).fetchone()
        person_id = save_person(db, _person(item), now) if post else None
        if person_id is None:                     # includes company pages, which have no /in/ URL
            skipped += 1
            continue
        when = _iso(item.get("createdAt") or item.get("createdAtTimestamp")) or post["posted_at"]
        comment = common.clean(item.get("commentary")) or ""
        new += db.execute("INSERT OR IGNORE INTO engagements VALUES (?,?,?,?,?,?)",
                          (person_id, kind, post["id"], comment, when, now.isoformat())).rowcount
    return new, skipped


# ── capture ──────────────────────────────────────────────────────────────────

def plan(cap: dict, n_sources: int) -> dict:
    """The most a capture could scrape and cost before the ceiling applies."""
    posts = n_sources * cap["max_posts_per_source"]
    engagers = posts * (cap["max_comments_per_post"] + cap["max_reactions_per_post"])
    usd = posts * USD_PER_POST + engagers * USD_PER_ENGAGER
    return {"sources": n_sources, "max_posts": posts, "max_engagers": engagers,
            "uncapped_usd": round(usd, 2), "ceiling_usd": cap["max_cost_usd"]}


def capture(db, client, now: datetime | None = None) -> dict:
    """Scrape new activity into `db`. Safe to repeat: known engagements are ignored, and a post
    whose scrape was cut short stays due for next time."""
    now = now or common.utcnow()
    cap, sources = settings("capture", CAPTURE_DEFAULTS), profile().get("sources") or []
    summary = Counter()
    problems: list[str] = []
    spent = 0.0

    def run(actor, body, unit_usd):
        nonlocal spent
        result = client.run(actor, body, max(0.01, cap["max_cost_usd"] - spent))
        spent += max(result.cost_usd, len(result.items) * unit_usd)   # Apify can report cost late
        if result.problem:
            problems.append(result.problem)
        return result

    # 1. Recent posts, one source at a time so each post is credited to the right one.
    since = now - timedelta(days=cap["lookback_days"])
    due = []
    for src in sources:
        if spent >= cap["max_cost_usd"]:
            problems.append(f"budget reached before {src['label']}")
            continue
        found = run(POSTS, {"targetUrls": [src["url"]], "maxPosts": cap["max_posts_per_source"],
                            "postedLimitDate": since.date().isoformat(), "scrapeComments": False,
                            "scrapeReactions": False, "includeReposts": False}, USD_PER_POST)
        for item in found.items:
            pid, posted = str(item.get("id") or ""), _iso((item.get("postedAt") or {}).get("timestamp"))
            if not pid or (posted and posted < since.isoformat()):
                continue
            stats, text = item.get("engagement") or {}, common.clean(item.get("content")) or ""
            db.execute(
                "INSERT INTO posts (id, url, source, topic, text, posted_at, comments, reactions) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT (id) DO UPDATE SET comments = excluded.comments, reactions = excluded.reactions",
                (pid, str(item.get("linkedinUrl") or "").split("?")[0], src["label"], src.get("topic"), text, posted,
                 stats.get("comments") or 0, stats.get("likes") or 0))
            summary["posts_seen"] += 1
            topics = [t.lower() for t in cap["topic_keywords"]]
            if (stats.get("comments") or 0) < cap["min_comments"] or (topics and not any(t in text.lower() for t in topics)):
                summary["posts_filtered_out"] += 1
                continue
            due.append(pid)
    db.commit()

    # 2. Who engaged: only posts with new activity, busiest first, while the budget allows.
    for actor, kind, count, done, limit in (
            (COMMENTS, "comment", "comments", "scraped_comments", cap["max_comments_per_post"]),
            (REACTIONS, "reaction", "reactions", "scraped_reactions", cap["max_reactions_per_post"])):
        if not limit:
            continue
        rows = [r for r in db.execute(f"SELECT * FROM posts WHERE {count} > COALESCE({done}, 0) ORDER BY {count} DESC")
                if r["id"] in due]
        chosen, planned = [], 0.0
        for r in rows:
            cost = min(r[count], limit) * USD_PER_ENGAGER
            if spent + planned + cost > cap["max_cost_usd"]:
                summary["posts_skipped_for_budget"] += 1
                continue
            chosen.append(r)
            planned += cost
        if not chosen:
            continue
        result = run(actor, {"posts": [r["url"] for r in chosen], "maxItems": limit, "profileScraperMode": "main"},
                     USD_PER_ENGAGER)
        new, skipped = _save_engagements(db, result.items, kind, now)
        summary[f"new_{kind}s"] += new
        summary["not_a_person_or_unknown_post"] += skipped
        if result.complete:
            db.executemany(f"UPDATE posts SET {done} = ? WHERE id = ?", [(r[count], r["id"]) for r in chosen])
        db.commit()

    # 3. Company size and industry, only for people those facts could still qualify.
    budget = int((cap["max_cost_usd"] - spent) / USD_PER_COMPANY)
    wanted = _companies_to_fetch(db, now)
    summary["companies_skipped_for_budget"] = max(0, len(wanted) - max(0, budget))
    if wanted := wanted[:max(0, budget)]:
        result = run(COMPANIES, {"companies": wanted}, USD_PER_COMPANY)
        for item in result.items:
            _save_company(db, item, now)
            summary["companies_enriched"] += 1
        if result.complete:                       # remember the ones not found, or we would pay again next run
            db.executemany("INSERT OR IGNORE INTO companies (slug, fetched_at) VALUES (?, ?)",
                           [(url_slug(u), now.isoformat()) for u in wanted])
        db.commit()

    return {**summary, "estimated_cost_usd": round(spent, 3), "problems": problems}


def _companies_to_fetch(db, now: datetime) -> list[str]:
    fresh = {r["slug"] for r in db.execute("SELECT slug FROM companies WHERE fetched_at > ?",
                                           ((now - timedelta(days=COMPANY_TTL_DAYS)).isoformat(),))}
    allowed, urls = profile()["icp"].get("countries") or [], {}
    for p in db.execute("SELECT * FROM people WHERE company_url IS NOT NULL"):
        slug = url_slug(p["company_url"])
        if (slug and slug not in fresh and geo_gate(p["country"], allowed)["pass"] is not False
                and persona.evaluate(p["title"], p["headline"])["decision"] != "fail"
                and not exclusion(p["company"], company_url=p["company_url"])):
            urls[slug] = p["company_url"]
    return list(urls.values())


def _save_company(db, item: dict, now: datetime) -> None:
    industry = item.get("industry") or item.get("industries")
    if isinstance(industry, list):
        industry = industry[0] if industry else None
    if isinstance(industry, dict):
        industry = industry.get("name")
    emp = next((item[k] for k in ("employeeCount", "employeesCount", "staffCount") if item.get(k) is not None), None)
    # People can link to a company by slug or by numeric id, so file it under both.
    for slug in {url_slug(item.get("linkedinUrl")), str(item.get("universalName") or "").lower(), str(item.get("id") or "")}:
        if slug:
            db.execute("INSERT OR REPLACE INTO companies VALUES (?,?,?,?,?,?,?)",
                       (slug, item.get("name") or item.get("companyName"), emp, industry, item.get("website"),
                        item.get("linkedinUrl"), now.isoformat()))


# ── ranking ──────────────────────────────────────────────────────────────────

def _is_buying(comment: str, phrases: list[str]) -> bool:
    return any(p.lower() in comment.lower() for p in phrases)


def engagement_score(events: list, cfg: dict, now: datetime) -> float:
    """0-1. Each engagement adds its weight, halved every half-life. Repeats add up with
    diminishing returns; a buying phrase counts more, "Congrats!" counts less."""
    total = 0.0
    for e in events:
        weight = cfg["weights"].get(e["kind"], 0.0)
        if e["kind"] == "comment":
            if _is_buying(e["comment"], cfg["buying_phrases"]):
                weight *= 1.5
            elif len(re.findall(r"\w{2,}", e["comment"])) <= 3:
                weight *= 0.5
        when = datetime.fromisoformat(e["occurred_at"] or e["seen_at"])
        age = max(0.0, (now - when).total_seconds() / 86400)
        total += weight * 0.5 ** (age / cfg["half_life_days"])
    return 1 - math.exp(-total)


def _why(events: list, cfg: dict, now: datetime) -> str:
    verbs = {"comment": "commented", "reaction": "reacted", "repost": "reposted"}
    counts = Counter((e["kind"], e["source"]) for e in events)
    parts = [f"{verbs[kind]} {n}x on {source}" for (kind, source), n in counts.most_common()]
    latest = max(e["occurred_at"] or e["seen_at"] for e in events)
    days = max(0, (now - datetime.fromisoformat(latest)).days)
    text = "; ".join(parts) + f"; latest {'today' if days == 0 else f'{days}d ago'}"
    if any(_is_buying(e["comment"], cfg["buying_phrases"]) for e in events):
        text += "; used a buying phrase"
    return text[0].upper() + text[1:]


def rank(db, cfg: Config, now: datetime | None = None, dnc: common.DoNotContact | None = None,
         new_only: bool = False) -> tuple[list[dict], list[dict], Counter]:
    """(ranked leads, rows for a human to check, counts by outcome)."""
    now, dnc, scoring = now or common.utcnow(), dnc or common.DoNotContact(), settings("scoring", SCORING_DEFAULTS)
    leads, review, counts = [], [], Counter()
    for p in db.execute("SELECT * FROM people").fetchall():
        if new_only and p["delivered_at"]:
            counts["already_delivered"] += 1
            continue
        co = db.execute("SELECT * FROM companies WHERE slug = ?", (url_slug(p["company_url"]),)).fetchone()
        lead = {**dict(p), "linkedin_url": f"https://www.{p['url']}" if p["url"]
                else f"https://www.linkedin.com/in/{p['member_id']}",
                "industry": co["industry"] if co else None, "emp_count": co["emp"] if co else None,
                "company_domain": co["website"] if co else None}
        if dnc.reason(lead):
            counts["do_not_contact"] += 1
            continue
        corpus = {p["company_url"].lower().rstrip("/"): {"name": co["name"], "emp": co["emp"],
                  "industry": co["industry"], "source_url": co["url"]}} if co else None
        obj = classify(lead, cfg, companies=corpus)
        if obj["verdict"] == "OUT" and obj["status"] == "decided":
            counts["not_a_fit"] += 1
            continue
        events = db.execute("SELECT e.*, p.url AS post_url, p.source, p.topic FROM engagements e "
                            "JOIN posts p ON p.id = e.post_id WHERE person_id = ? "
                            "ORDER BY COALESCE(occurred_at, seen_at) DESC", (p["id"],)).fetchall()
        if not events:
            continue
        share = scoring["fit_share"]
        said = next((e for e in events if e["comment"]), events[0])
        lead |= {
            "score": round(100 * (share * fit_score(obj, lead) + (1 - share) * engagement_score(events, scoring, now))),
            "why": _why(events, scoring, now), "topic": said["topic"], "last_comment": said["comment"],
            "last_post_url": said["post_url"], "engagements": len(events), "source": said["source"],
            "last_engaged_at": (events[0]["occurred_at"] or events[0]["seen_at"])[:10],
            "priority": obj["priority"], "confidence": obj["confidence"], "flags": "; ".join(obj.get("flags", [])),
        }
        if obj["verdict"] == "IN":
            leads.append(lead)
        else:
            rules = obj["rules"]
            unknown = next((rules[k]["reason"].split(" -> ")[0] for k in ("size", "geo") if rules[k]["pass"] is None), None)
            unclear = f"unclear job title: {lead['title'] or lead['headline']}" if rules["persona"]["pass"] is None else None
            lead["reason"] = unknown or unclear or lead["flags"]
            review.append(lead)
    leads.sort(key=lambda r: (-r["score"], r["name"] or ""))
    review.sort(key=lambda r: (-r["score"], r["name"] or ""))
    for i, lead in enumerate(leads, 1):
        lead["rank"] = i
    counts |= {"leads": len(leads), "needs_review": len(review)}
    return leads, review, counts


def mark_delivered(db, leads: list[dict], now: datetime | None = None) -> None:
    """Call only after the list has safely reached its destination."""
    db.executemany("UPDATE people SET delivered_at = COALESCE(delivered_at, ?) WHERE id = ?",
                   [((now or common.utcnow()).isoformat(), lead["id"]) for lead in leads])
    db.commit()


# ── command line ─────────────────────────────────────────────────────────────

def _show(leads: list[dict], limit: int = 10) -> None:
    for lead in leads[:limit]:
        print(f"  {lead['rank']:>3}  {lead['score']:>3}  {lead['name']}, {lead['title'] or lead['headline']} at {lead['company']}")
        print(f"            {lead['why']}")


def _demo() -> int:
    """The whole flow on made-up people, with Apify replaced by a recorded-style fixture."""
    from .apify import Run
    use_profile(DEFAULT_PROFILE)
    data = json.loads((common.ROOT / "examples" / "competitor_leads_demo.json").read_text(encoding="utf-8"))
    now = datetime.fromisoformat(data["now"])

    class Replay:
        def run(self, actor, body, max_usd):
            targets = body.get("targetUrls")
            return Run(items=[i for i in data[actor] if not targets or i.get("_source") in targets])

    db = common.open_db(":memory:", SCHEMA)
    print("capture:", json.dumps(capture(db, Replay(), now)))
    leads, review, counts = rank(db, Config(), now, common.DoNotContact(os.devnull))
    print("result: ", dict(counts), "\n\n rank score")
    _show(leads)
    print("\n for a human to check:")
    for r in review:
        print(f"       {r['name']}: {r['reason']}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="engine.competitor_leads", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo", help="run on made-up data")
    for name, text in (("capture", "scrape new activity"), ("leads", "rank and export leads")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--profile", default=str(DEFAULT_PROFILE))
        p.add_argument("--db", default=str(common.DATA_DIR / "competitor_leads.db"))
        if name == "capture":
            p.add_argument("--dry-run", action="store_true", help="show the plan; no network, no cost")
        else:
            p.add_argument("--out", default=str(common.DATA_DIR / "leads.csv"))
            p.add_argument("--review-out", default=str(common.DATA_DIR / "leads_review.csv"))
            p.add_argument("--new-only", action="store_true", help="only people not delivered before")
            p.add_argument("--sheet", help="also upsert into this Google Sheet id")
    args = ap.parse_args(argv)
    if args.cmd == "demo":
        return _demo()

    common.load_env()
    try:
        use_profile(args.profile)
        cfg = Config.from_env()
    except ProfileError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.cmd == "capture":
        sources = profile().get("sources") or []
        if not sources:
            print("error: the profile lists no sources to watch", file=sys.stderr)
            return 2
        info = plan(settings("capture", CAPTURE_DEFAULTS), len(sources))
        print(f"plan: up to {info['max_posts']} posts from {info['sources']} sources; "
              f"stops at ${info['ceiling_usd']:.2f} (about ${info['uncapped_usd']:.2f} without the ceiling)")
        if args.dry_run:
            return 0
        token = os.getenv("APIFY_TOKEN")
        if not token:
            print("error: set APIFY_TOKEN in .env", file=sys.stderr)
            return 2
        result = capture(common.open_db(args.db, SCHEMA), Apify(token))
        for problem in result.pop("problems"):
            print(f"  ! {problem}", file=sys.stderr)
            result["incomplete"] = True
        print(json.dumps(result, indent=2))
        return 1 if result.get("incomplete") else 0

    db = common.open_db(args.db, SCHEMA)
    leads, review, counts = rank(db, cfg, new_only=args.new_only)
    common.write_csv(args.out, LEAD_COLUMNS, leads)
    common.write_csv(args.review_out, REVIEW_COLUMNS, review)
    print(f"{dict(counts)}\nwrote {args.out} and {args.review_out}")
    _show(leads)
    if args.sheet:
        from . import sheets
        sent = sheets.push(leads, LEAD_COLUMNS, args.sheet, os.getenv("GOOGLE_SHEETS_CREDS"))
        if not sent["ok"]:
            print(f"error: Sheet not updated ({sent['reason']}); these leads stay new", file=sys.stderr)
            return 1
        print(f"sheet: {sent['updated']} updated, {sent['appended']} added")
    mark_delivered(db, leads)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
