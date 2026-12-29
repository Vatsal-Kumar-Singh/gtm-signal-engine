"""Sort replies, score engagement, and draft the right next message for each person.

    python -m engine.nurture demo
    python -m engine.nurture import --in forms.csv --kind form_fill
    python -m engine.nurture import --in data/linkedin_status.csv --kind reply
    python -m engine.nurture run [--slack] [--hubspot]      # sorts, scores, writes data/nurture/drafts.csv
    python -m engine.nurture approve                        # writes the approved ones to data/nurture/outbox-*.csv

It never sends email. Approved messages go to an outbox file for you or your mail tool to send.
Replies are sorted by plain rules first; an unsubscribe always wins, and anything unclear waits for you.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from classifier.config import DEFAULT_PROFILE, PROMPTS_DIR, Config, ProfileError, profile, use_profile

from . import common
from .common import check_email, post_slack, profile_identity, settings, slack_escape
from .hubspot import HubSpot, HubSpotError

DEFAULTS = {
    "half_life_days": 14, "points": {}, "alert_at": 60, "not_now_days": 60, "out_of_office_days": 7,
    "min_days_between": 3, "max_late_days": 14, "booking_link": "", "hubspot_status_property": "", "journeys": {},
    "email_footer": 'Not useful? Reply "stop" and I will not write again.',
}
LABELS = ("interested", "not_now", "not_relevant", "out_of_office", "unsubscribe", "unsure")
KINDS = ("reply", "lead", "form_fill", "meeting_booked", "meeting_cancelled", "meeting_attended", "meeting_no_show",
         "unsubscribe", "email_open", "email_click", "page_visit", "pricing_visit")
FIELDS = ("first_name", "name", "title", "company", "topic", "offer", "seller", "booking_link", "meeting_time")
MAX_PER_DAY = 3               # of one kind: link scanners open and click everything at once
TEXT_COLUMNS, TIME_COLUMNS = ("text", "reply", "message", "body"), ("at", "replied_at", "date", "timestamp", "created_at")
DRAFT_COLUMNS = ["approve", "id", "name", "company", "status", "score", "channel", "subject", "text", "last_reply", "email", "linkedin_url"]
PEOPLE_COLUMNS = ["name", "company", "status", "score", "why", "last_activity", "last_reply", "email", "linkedin_url"]
REVIEW_COLUMNS = ["event_id", "name", "company", "reply", "at", "email", "linkedin_url"]
OUTBOX_COLUMNS = ["channel", "email", "name", "subject", "text", "linkedin_url"]

# Everything is worked out from the events each time, so there is no status to get out of step.
SCHEMA = """
CREATE TABLE IF NOT EXISTS people (
  id INTEGER PRIMARY KEY, email TEXT UNIQUE, url TEXT UNIQUE, member_id TEXT UNIQUE, lead TEXT NOT NULL,
  score_alerted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, fingerprint TEXT UNIQUE NOT NULL, person_id INTEGER NOT NULL REFERENCES people(id),
  kind TEXT NOT NULL, at TEXT NOT NULL, text TEXT, meeting_at TEXT, label TEXT, labelled_by TEXT, alerted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, person_id INTEGER NOT NULL REFERENCES people(id), event_id INTEGER NOT NULL,
  step INTEGER NOT NULL, subject TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'draft', approved_at TEXT,
  UNIQUE (event_id, step));
"""


# ── sorting replies ──────────────────────────────────────────────────────────

def _any(*patterns: str):
    return re.compile("|".join(patterns), re.IGNORECASE)


_UNSUBSCRIBE = _any(r"\bunsubscribe", r"\bopt(ing)?[ -]?out\b", r"\b(remove|delete) (me|my)\b", r"\btake me off\b",
                    r"\bstop (e-?mailing|messaging|contacting|writing|sending|spamming)", r"^\W*stop\W*$", r"\bleave me alone\b",
                    r"\b(do not|don'?t|never) (contact|e-?mail|message|write( to)?|text) (me|us)\b", r"\bgdpr\b",
                    r"\b(this is|report(ed|ing)?( (this|you))?( as)?) spam\b")
_AWAY = _any(r"\bout of (the )?office\b", r"\bautomat(ic|ed) (reply|response)\b", r"\bauto-?reply\b", r"\bOOO\b",
             r"\bon (annual|parental|maternity|paternity|sick|medical)? ?leave\b", r"\bon (vacation|holiday)\b", r"\blimited access to (my )?e-?mail")
_NO = _any(r"\b(not|n'?t|no longer|never|isn'?t) (\w+ )?interested\b", r"\bno interest\b", r"\b(not|isn'?t) (\w+ )?(relevant|a (good )?fit|for us|for me)\b",
           r"\bwrong person\b", r"\bno longer (work|with|at)\b", r"\b(do not|don'?t) (\w+ )?need\b", r"\balready (have|use|work with)\b(?!.{0,20}\b(call|meeting)\b)",
           r"\bno,? thank", r"^\W*no\W*$", r"\bI'?ll pass\b", r"\bnot looking\b")
_LATER = _any(r"\bnot (right )?now\b", r"\bnot (at the moment|yet|a priority|this (month|quarter|year))\b", r"\bnext (month|quarter|year|spring|summer|autumn|fall|winter)\b",
              r"\b(maybe|perhaps|talk|speak) later\b", r"\b(check|circle|come|get|reach) (back|out)( to (me|us))? (in|after|next|later)\b",
              r"\bin (a few|a couple of|\d+) (weeks|months)\b", r"\bno budget\b", r"\btoo busy\b", r"\bbad timing\b", r"\btiming is(n'?t| not)")
_YES = _any(r"\binterested\b", r"\btell me more\b", r"\bsend (me |us |over |it |the |some |more |your )*(over|info|information|details|pricing|prices|deck|more)\b",
            r"\bsounds (good|great|useful|interesting)\b", r"\blet'?s (talk|chat|meet|do|set|schedule|book)\b", r"\bhappy to (chat|talk|meet|connect)\b",
            r"\bhow much\b", r"\bwhat (does|would|do) (it|this|you) (cost|charge)\b", r"\bpricing\b", r"\byes\b", r"\b(book|schedule|set up) (a|some|the) (call|time|meeting|demo)\b",
            r"\bcall me\b")
_QUOTED = re.compile(r"(?m)^(>.*|On .{5,200}wrote:.*|-+ ?Original Message ?-+.*|_{10,}|From: .*)$")


def own_words(text: str) -> str:
    """The reply without the quoted message under it, which would otherwise be sorted as if they wrote it."""
    text = (text or "").replace("\r\n", "\n").replace("\u2019", "'")
    cut = _QUOTED.search(text)
    return (text[:cut.start()] if cut else text).strip()


def sort_by_rules(text: str) -> str:
    text = own_words(text)
    if _UNSUBSCRIBE.search(text):
        return "unsubscribe"
    no, later = bool(_NO.search(text)), bool(_LATER.search(text))
    yes = bool(_YES.search(_NO.sub(" ", text)))           # "not interested" must not count as "interested"
    if _AWAY.search(text):
        return "unsure" if yes or no else "out_of_office"
    if yes:
        return "unsure" if no or later else "interested"
    return "not_now" if later else "not_relevant" if no else "unsure"


def sort_by_llm(text: str, cfg: Config) -> str:
    """Only for replies the rules could not sort. Contact details are removed first."""
    from classifier import gemini
    text = re.sub(r"\S+@\S+|https?://\S+|\+?\d[\d ()./-]{7,}\d", "[removed]", own_words(text))[:2000].replace("</reply>", "")
    prompt = (PROMPTS_DIR / "reply.md").read_text(encoding="utf-8").replace("{reply}", text)
    try:
        answer = gemini._extract_json(gemini._raw_call(cfg.gemini_model, cfg.gemini_api_key, prompt))
    except Exception:                                     # any failure means a human decides
        return "unsure"
    ok = isinstance(answer, dict) and answer.get("sure") is True and answer.get("label") in LABELS
    return answer["label"] if ok else "unsure"


def sort_replies(db, cfg: Config) -> Counter:
    counts, llm = Counter(), cfg.judge_mode != "off" and bool(cfg.gemini_api_key)
    for e in db.execute("SELECT * FROM events WHERE kind = 'reply' AND (label IS NULL OR (label = 'unsure' AND labelled_by = 'rules'))").fetchall():
        label, by = e["label"] or sort_by_rules(e["text"]), "rules"
        if label == "unsure" and llm:
            label, by = sort_by_llm(e["text"], cfg), "llm"
        db.execute("UPDATE events SET label = ?, labelled_by = ? WHERE id = ?", (label, by, e["id"]))
        counts[label] += 1
    db.commit()
    return counts


def wait_days(text: str, default: int) -> int:
    """How long a "not now" asks for."""
    text = own_words(text).lower()
    if m := re.search(r"\bin (a few|a couple of|\d+) (week|month)s?\b", text):
        n = {"a few": 3, "a couple of": 2}.get(m[1]) or int(m[1])
        return min(max(n, 1) * (7 if m[2] == "week" else 30), 365)
    return next((d for phrase, d in (("next month", 30), ("next quarter", 90), ("next year", 180)) if phrase in text), default)


# ── importing events ─────────────────────────────────────────────────────────

def parse_time(value) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.astimezone()     # no zone given: this computer's


def _utc(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat(timespec="seconds")


def import_events(db, rows: list[dict], leads: list[dict], kind: str | None, now: datetime) -> tuple[Counter, list[str]]:
    """`rows` are raw CSV rows and `leads` the same rows with canonical names. Importing a file twice is safe."""
    counts, problems = Counter(), []
    for n, (raw, lead) in enumerate(zip(rows, leads), 2):
        raw = {re.sub(r"[\s\-]+", "_", (k or "").strip().lower()): common.unguard(v) for k, v in raw.items() if isinstance(v, str)}
        what = (raw.get("kind") or kind or "").strip().lower()
        text = next((raw[c] for c in TEXT_COLUMNS if (raw.get(c) or "").strip()), None)
        stamp = next((raw[c] for c in TIME_COLUMNS if (raw.get(c) or "").strip()), None)
        at, meeting = parse_time(stamp) if stamp else now, parse_time(raw.get("meeting_at")) if raw.get("meeting_at") else None
        if what not in KINDS:
            problems.append(f"line {n}: unknown kind '{what}'; use one of {', '.join(KINDS)}")
        elif what == "reply" and not text:
            counts["no_reply_yet"] += 1
        elif at is None:
            problems.append(f"line {n}: cannot read the date '{stamp}'; use 2026-01-31 or 2026-01-31T14:00+00:00")
        elif what == "meeting_booked" and not meeting:
            problems.append(f"line {n}: a meeting needs a meeting_at time")
        elif not (person := _person(db, lead)):
            problems.append(f"line {n}: no usable email or LinkedIn profile")
        else:
            key = "|".join([str(person), what, _utc(at) if stamp else "", text or "", _utc(meeting) if meeting else ""])
            new = db.execute("INSERT OR IGNORE INTO events (fingerprint, person_id, kind, at, text, meeting_at) VALUES (?, ?, ?, ?, ?, ?)",
                             (hashlib.sha256(key.encode()).hexdigest(), person, what, _utc(min(at, now)), text, _utc(meeting) if meeting else None)).rowcount
            counts["imported" if new else "already_imported"] += 1
    db.commit()
    return counts, problems


def _person(db, lead: dict) -> int | None:
    """Find or create the person, filling in whatever we did not know."""
    ids = dict(zip(("member_id", "url"), profile_identity(lead.get("linkedin_url"))))
    ids["email"] = check_email(lead.get("email"))[0]
    ids = {k: v for k, v in ids.items() if v}
    if not ids:
        return None
    found = {r["id"]: r for k, v in ids.items() for r in db.execute(f"SELECT * FROM people WHERE {k} = ?", (v,))}
    if not found:
        cols = ", ".join(ids)
        return db.execute(f"INSERT INTO people ({cols}, lead) VALUES ({', '.join('?' * len(ids))}, ?)", (*ids.values(), json.dumps(lead))).lastrowid
    keep, *others = sorted(found.values(), key=lambda r: r["id"])
    known = {k: keep[k] for k in ("email", "url", "member_id")}
    info = json.loads(keep["lead"])
    for other in others:                                  # this row shows they are one person, unless their profiles differ
        if any(known[k] and other[k] and known[k] != other[k] for k in ("url", "member_id")):
            continue
        db.execute("UPDATE events SET person_id = ? WHERE person_id = ?", (keep["id"], other["id"]))
        db.execute("UPDATE messages SET person_id = ? WHERE person_id = ?", (keep["id"], other["id"]))
        db.execute("DELETE FROM people WHERE id = ?", (other["id"],))
        known |= {k: known[k] or other[k] for k in known}
        info = {**json.loads(other["lead"]), **{k: v for k, v in info.items() if v}}
    taken = {k for k, v in ids.items() if db.execute(f"SELECT 1 FROM people WHERE {k} = ? AND id != ?", (v, keep["id"])).fetchone()}
    known |= {k: known[k] or v for k, v in ids.items() if k not in taken}
    info = {**{k: v for k, v in lead.items() if v}, **{k: v for k, v in info.items() if v}}
    db.execute("UPDATE people SET email = ?, url = ?, member_id = ?, lead = ? WHERE id = ?", (*known.values(), json.dumps(info), keep["id"]))
    return keep["id"]


# ── working out where someone is ─────────────────────────────────────────────

def standing(events: list, cfg: dict) -> dict:
    """{status, journey (the event that started it, or None), start, pause_until} from everything that happened."""
    s = {"status": "new", "journey": None, "name": None, "start": None, "pause_until": None}

    def begin(status, name, event, start=None):
        s.update(status=status, journey=event if cfg["journeys"].get(name) else None, name=name,
                 start=start or datetime.fromisoformat(event["at"]), pause_until=None)

    for e in events:
        kind, at = e["label"] or "unsure" if e["kind"] == "reply" else e["kind"], datetime.fromisoformat(e["at"])
        if kind == "unsubscribe":
            return {**s, "status": "opted_out", "journey": None}
        if s["status"] == "closed" and kind not in ("interested", "form_fill", "meeting_booked"):
            continue
        if kind == "out_of_office":
            s["pause_until"] = at + timedelta(days=cfg["out_of_office_days"])
        elif kind == "not_now":
            begin("not_now", kind, e, at + timedelta(days=wait_days(e["text"], cfg["not_now_days"])))
        elif kind in ("interested", "form_fill", "meeting_booked", "meeting_no_show"):
            begin({"form_fill": "engaged", "meeting_booked": "meeting"}.get(kind, kind), kind, e)
        elif kind in ("not_relevant", "unsure", "meeting_attended", "meeting_cancelled"):
            begin({"not_relevant": "closed", "unsure": "needs_you"}.get(kind, kind), None, e)
        elif kind == "lead" and s["status"] == "new":
            begin("nurture", kind, e)
    return s


def score(events: list, cfg: dict, now: datetime) -> tuple[int, str]:
    """0-100 from recent activity; each event halves in weight every half_life_days."""
    total, parts, per_day = 0.0, Counter(), Counter()
    for e in events:
        kind = e["label"] if e["kind"] == "reply" else e["kind"]
        points = cfg["points"].get(kind, 0)
        per_day[kind, e["at"][:10]] += 1
        if not points or per_day[kind, e["at"][:10]] > MAX_PER_DAY:
            continue
        age = max(0.0, (now - datetime.fromisoformat(e["at"])).total_seconds() / 86400)
        total += points * 0.5 ** (age / cfg["half_life_days"])
        parts[kind] += 1
    return min(100, round(total)), ", ".join(f"{k.replace('_', ' ')} x{n}" for k, n in parts.most_common())


def due(db, person, st: dict, cfg: dict, now: datetime) -> tuple[int, dict] | None:
    """The next message this person should get right now, or None."""
    e = st["journey"]
    if not e or (st["pause_until"] and now < st["pause_until"]):
        return None
    steps = cfg["journeys"][st["name"]]
    sent = {m["step"]: m["approved_at"] for m in db.execute("SELECT * FROM messages WHERE event_id = ? AND status = 'approved'", (e["id"],))}
    if st["name"] == "meeting_booked":
        meeting = datetime.fromisoformat(e["meeting_at"])
        open_now = [i for i, x in enumerate(steps) if meeting - timedelta(hours=x["before_hours"]) <= now < meeting]
        step = min(open_now, key=lambda i: steps[i]["before_hours"], default=None)     # only the latest reminder
        return None if step is None or step in sent else (step, steps[step])
    step = max(sent, default=-1) + 1
    if step >= len(steps):
        return None
    ready = (datetime.fromisoformat(sent[step - 1]) if step else st["start"]) + timedelta(days=steps[step]["after_days"])
    last = db.execute("SELECT MAX(approved_at) FROM messages WHERE person_id = ? AND status = 'approved'", (person["id"],)).fetchone()[0]
    # An answer to someone who wrote to us does not have to wait its turn.
    if last and st["name"] not in ("interested", "form_fill") and now < datetime.fromisoformat(last) + timedelta(days=cfg["min_days_between"]):
        return None
    if now < ready or (not step and now > ready + timedelta(days=cfg["max_late_days"])):
        return None
    return step, steps[step]


# ── drafting and approval ────────────────────────────────────────────────────

def _texts(value) -> list[str]:
    return [value] if isinstance(value, str) else list(value)


def check_settings(cfg: dict) -> None:
    for name, steps in cfg["journeys"].items():
        for i, step in enumerate(steps, 1):
            for text in _texts(step["subject"]) + _texts(step["text"]):
                if unknown := set(re.findall(r"\{([^{}]*)\}", text)) - set(FIELDS):
                    raise ProfileError(f"nurture.journeys.{name} message {i}: unknown merge field {sorted(unknown)}; use {list(FIELDS)}")


def render(texts, values: dict) -> str | None:
    for text in _texts(texts):
        if all(values.get(f) for f in re.findall(r"\{(\w+)\}", text)):
            return re.sub(r"\{(\w+)\}", lambda m: str(values[m.group(1)]), text)
    return None


def _link(p) -> str | None:
    return f"https://www.{p['url']}" if p["url"] else f"https://www.linkedin.com/in/{p['member_id']}" if p["member_id"] else None


def _contact(p, lead: dict) -> dict:
    return {**lead, "email": p["email"], "linkedin_url": _link(p), "member_id": p["member_id"]}


def _events(db, person_id: int) -> list:
    return db.execute("SELECT * FROM events WHERE person_id = ? ORDER BY at, id", (person_id,)).fetchall()


def run(db, judge: Config, dnc: common.DoNotContact, now: datetime) -> dict:
    """Sort new replies, then return {people, drafts, review, hot, skipped}."""
    cfg, seller = settings("nurture", DEFAULTS), profile()["seller"]
    out = {"people": [], "drafts": [], "review": [], "hot": [], "skipped": []}
    sort_replies(db, judge)
    db.execute("DELETE FROM messages WHERE status = 'draft'")
    for p in db.execute("SELECT * FROM people").fetchall():
        events, lead = _events(db, p["id"]), json.loads(p["lead"])
        contact, st = _contact(p, lead), standing(events, cfg)
        if st["status"] == "opted_out":
            dnc.add(contact, "asked to stop")
        elif dnc.reason(contact):
            st = {**st, "status": "opted_out", "journey": None}
        points, why = score(events, cfg, now)
        replies = [e for e in events if e["kind"] == "reply"]
        row = {**contact, "status": st["status"], "score": points, "why": why, "person_id": p["id"],
               "last_activity": events[-1]["at"][:10], "last_reply": own_words(replies[-1]["text"]) if replies else None}
        out["people"].append(row)
        if st["status"] == "opted_out":
            continue
        if st["status"] == "needs_you":
            e = next(e for e in reversed(replies) if e["label"] == "unsure")
            out["review"].append({**row, "event_id": e["id"], "reply": own_words(e["text"]), "at": e["at"][:10]})
        fresh = [e["id"] for e in replies if e["label"] == "interested" and not e["alerted"]]
        if points < cfg["alert_at"] / 2:                  # cooled off: a new peak is news again
            db.execute("UPDATE people SET score_alerted = 0 WHERE id = ?", (p["id"],))
        high = points >= cfg["alert_at"] and not p["score_alerted"] and st["status"] not in ("closed", "needs_you")
        if (fresh and st["status"] == "interested") or high:
            out["hot"].append({**row, "event_ids": fresh, "high": high,
                               "reason": "replied: interested" if fresh else f"score {points}"})
        if step := due(db, p, st, cfg, now):
            meeting = parse_time(st["journey"]["meeting_at"]) if st["journey"]["meeting_at"] else None
            values = {**lead, "first_name": lead.get("first_name") or (lead.get("name") or "").split(" ")[0],
                      "offer": seller.get("offer"), "seller": seller.get("company"), "booking_link": cfg["booking_link"],
                      "meeting_time": f"{meeting.astimezone(now.tzinfo):%a %d %b, %H:%M (UTC%z)}" if meeting else None}
            subject, text = render(step[1]["subject"], values), render(step[1]["text"], values)
            if not subject or not text:
                out["skipped"].append(f"{row.get('name') or row['email']}: no draft, a field used by the {st['name']} message is empty")
                continue
            if p["email"]:
                text += f"\n\n{cfg['email_footer']}"
            new = db.execute("INSERT INTO messages (person_id, event_id, step, subject, text) VALUES (?, ?, ?, ?, ?)",
                             (p["id"], st["journey"]["id"], step[0], subject, text)).lastrowid
            out["drafts"].append({**row, "approve": "", "id": new, "subject": subject, "text": text,
                                  "channel": "email" if p["email"] else "linkedin"})
    db.commit()
    for key in ("people", "drafts", "hot"):
        out[key].sort(key=lambda r: -r["score"])
    return out


def approve(db, rows: list[dict], dnc: common.DoNotContact, now: datetime) -> tuple[list[dict], Counter, list[str]]:
    """(messages to hand over, counts, problems). Checks again that each one is still the right message."""
    cfg, outbox, counts, problems = settings("nurture", DEFAULTS), [], Counter(), []
    for row in rows:
        answer = (row.get("approve") or "").strip().lower()
        if not answer or answer in ("no", "n", "skip"):
            counts["not_approved"] += 1
            continue
        m = db.execute("SELECT * FROM messages WHERE id = ? AND status = 'draft'", ((row.get("id") or "").strip(),)).fetchone()
        who = f"row {row.get('id')} ({row.get('name')})"
        if not m:
            problems.append(f"{who}: not a current draft; run again")
            continue
        p = db.execute("SELECT * FROM people WHERE id = ?", (m["person_id"],)).fetchone()
        contact, st = _contact(p, json.loads(p["lead"])), standing(_events(db, p["id"]), cfg)
        if answer == "stop":
            dnc.add(contact, "stopped by you")
            counts["stopped"] += 1
            continue
        if answer not in ("yes", "y", "approve", "approved"):
            problems.append(f"{who}: '{answer}' is not yes, no or stop")
            continue
        now_due = due(db, p, st, cfg, now)
        if dnc.reason(contact) or not now_due or (st["journey"]["id"], now_due[0]) != (m["event_id"], m["step"]):
            problems.append(f"{who}: something changed since this was drafted; run again")
            continue
        subject, text = (common.unguard(row.get(k) or "").replace("\r\n", "\n").strip() for k in ("subject", "text"))
        if not text or not subject or re.search(r"\{\w*\}", subject + text):
            problems.append(f"{who}: the subject or text is empty or has an unfilled {{field}}")
            continue
        db.execute("UPDATE messages SET status = 'approved', subject = ?, text = ?, approved_at = ? WHERE id = ?", (subject, text, _utc(now), m["id"]))
        outbox.append({**contact, "subject": subject, "text": text, "channel": "email" if p["email"] else "linkedin"})
        counts["approved"] += 1
    return outbox, counts, problems                       # the caller commits once the outbox file is written


# ── Slack and HubSpot (only when asked) ──────────────────────────────────────

def alert_slack(db, webhook: str, hot: list[dict], post=requests.post) -> str | None:
    if not hot:
        return None
    lines = [f"*{len(hot)} {'person needs' if len(hot) == 1 else 'people need'} a follow-up*"]
    for x in hot[:20]:
        said = f"\n   “{slack_escape(x['last_reply'][:200])}”" if x["event_ids"] else ""
        lines.append(f"• *{slack_escape(x.get('name') or x['email'])}* at {slack_escape(x.get('company') or 'unknown')}: {x['reason']} ({slack_escape(x['why'])}){said}")
    if len(hot) > 20:
        lines.append(f"…and {len(hot) - 20} more")
    if problem := post_slack(webhook, "\n".join(lines), post):
        return problem
    for x in hot:
        db.executemany("UPDATE events SET alerted = 1 WHERE id = ?", [(i,) for i in x["event_ids"]])
        if x["high"]:
            db.execute("UPDATE people SET score_alerted = 1 WHERE id = ?", (x["person_id"],))
    db.commit()
    return None


def sync_hubspot(client: HubSpot, people: list[dict], dnc: common.DoNotContact) -> tuple[Counter, list[str]]:
    """Write each person's status to your own HubSpot property. Only contacts that already exist, only that property."""
    prop, counts, problems = settings("nurture", DEFAULTS)["hubspot_status_property"], Counter(), []
    people = [x for x in people if x["email"]]
    try:
        have = client.contacts_by_email([x["email"] for x in people], [prop, "email", "hs_email_optout"]) if people else {}
    except HubSpotError as exc:
        return counts, [f"HubSpot lookup failed, nothing written: {exc}"]
    for x in people:
        contact = have.get(x["email"])
        if not contact:
            counts["not_in_hubspot"] += 1
            continue
        if str(contact["properties"].get("hs_email_optout")).lower() == "true" and x["status"] != "opted_out":
            dnc.add(x, "opted out in HubSpot")
            counts["opted_out_there"] += 1
            x["status"] = "opted_out"
        if contact["properties"].get(prop) == x["status"]:
            counts["unchanged"] += 1
            continue
        try:
            client.update_contact(contact["id"], {prop: x["status"]})
            counts["updated"] += 1
        except HubSpotError as exc:
            problems.append(f"HubSpot, {x.get('name') or 'a contact'}: {exc}")
    return counts, problems


# ── command line ─────────────────────────────────────────────────────────────

def read_rows(path) -> list[dict]:
    try:
        with Path(path).open(newline="", encoding="utf-8-sig") as fh:
            return list(csv.DictReader(fh))
    except UnicodeDecodeError:
        raise ValueError(f"{path}: save it as 'CSV UTF-8', or accents would be garbled") from None


def _show(out: dict) -> None:
    print("status:", dict(Counter(x["status"] for x in out["people"])))
    for x in out["hot"]:
        print(f"  hot     {x.get('name') or x['email']}: {x['reason']}")
    for x in out["review"]:
        print(f"  you     #{x['event_id']} {x.get('name') or x['email']}: {x['reply'][:90]!r}")
    for x in out["drafts"]:
        print(f"  draft   {x.get('name') or x['email']} [{x['status']}]: {x['subject']}")


def _demo() -> int:
    use_profile(DEFAULT_PROFILE)
    path, now = common.ROOT / "examples" / "nurture_demo.csv", datetime(2026, 1, 12, 9, tzinfo=timezone.utc)
    db, dnc = common.open_db(":memory:", SCHEMA), common.DoNotContact(os.devnull)
    dnc.add = lambda lead, reason: print(f"  never contact again: {lead['name']} ({reason})")
    print("import:", dict(import_events(db, read_rows(path), common.read_leads(path), None, now)[0]))
    out = run(db, Config(), dnc, now)
    _show(out)
    print("\nexample draft:\n" + "\n".join("    " + line for line in out["drafts"][0]["text"].split("\n")))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="engine.nurture", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo", help="run on made-up data")
    folder, p = common.DATA_DIR / "nurture", {}
    for name, text in (("import", "add events from a CSV"), ("run", "sort, score and draft"), ("approve", "hand over approved drafts"),
                       ("label", "sort a reply yourself")):
        p[name] = sub.add_parser(name, help=text)
        p[name].add_argument("--profile", default=str(DEFAULT_PROFILE))
        p[name].add_argument("--db", default=str(common.DATA_DIR / "nurture.db"))
        p[name].add_argument("--dir", default=str(folder), help="where the CSV files go")
    p["import"].add_argument("--in", dest="path", required=True)
    p["import"].add_argument("--kind", choices=KINDS, help="for files without a kind column")
    p["run"].add_argument("--slack", action="store_true", help="post new hot people to Slack")
    p["run"].add_argument("--hubspot", action="store_true", help="write statuses to nurture.hubspot_status_property")
    p["label"].add_argument("--id", type=int, required=True)
    p["label"].add_argument("--as", dest="label", choices=[x for x in LABELS if x != "unsure"], required=True)
    args = ap.parse_args(argv)
    if args.cmd == "demo":
        return _demo()
    common.load_env()
    try:
        use_profile(args.profile)
        check_settings(settings("nurture", DEFAULTS))
        return _run(args, common.open_db(args.db, SCHEMA), Path(args.dir), datetime.now().astimezone())
    except (ProfileError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def _run(args, db, folder: Path, now: datetime) -> int:
    dnc, problems = common.DoNotContact(), []
    if args.cmd == "import":
        counts, problems = import_events(db, read_rows(args.path), common.read_leads(args.path), args.kind, now)
        print(dict(counts))
    elif args.cmd == "label":
        if not db.execute("UPDATE events SET label = ?, labelled_by = 'you' WHERE id = ? AND kind = 'reply'", (args.label, args.id)).rowcount:
            raise ValueError(f"there is no reply #{args.id}")
        db.commit()
        print("done. Use run to update the drafts")
    elif args.cmd == "approve":
        outbox, counts, problems = approve(db, read_rows(folder / "drafts.csv"), dnc, now)
        if outbox:
            path = folder / f"outbox-{now:%Y%m%d-%H%M%S}.csv"      # a new file each time, so none is lost
            common.write_csv(path, OUTBOX_COLUMNS, outbox)
            print(f"wrote {path}. Nothing has been sent: send these yourself or load them into your mail tool")
        db.commit()
        print(dict(counts))
    else:
        judge, webhook, token = Config.from_env(), os.getenv("SLACK_WEBHOOK_URL"), os.getenv("HUBSPOT_TOKEN")
        if (args.slack and not webhook) or (args.hubspot and not token):
            raise ProfileError("set SLACK_WEBHOOK_URL for --slack and HUBSPOT_TOKEN for --hubspot in .env")
        if args.hubspot and not settings("nurture", DEFAULTS)["hubspot_status_property"]:
            raise ProfileError("set nurture.hubspot_status_property in the profile for --hubspot")
        out = run(db, judge, dnc, now)
        if args.hubspot:
            counts, failed = sync_hubspot(HubSpot(token), out["people"], dnc)
            print("HubSpot:", dict(counts))
            problems += failed
            if counts["opted_out_there"]:
                out = run(db, judge, dnc, now)             # drop drafts for people who opted out over there
        for name, columns, key in (("drafts", DRAFT_COLUMNS, "drafts"), ("people", PEOPLE_COLUMNS, "people"), ("review", REVIEW_COLUMNS, "review")):
            common.write_csv(folder / f"{name}.csv", columns, out[key])
        _show(out)
        for note in out["skipped"]:
            print(f"  skipped {note}")
        print(f"wrote {folder}. Put yes, no or stop in the approve column of drafts.csv, then run approve")
        if args.slack and (failed := alert_slack(db, webhook, out["hot"])):
            problems.append(failed)
    for problem in problems:
        print(f"  ! {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
