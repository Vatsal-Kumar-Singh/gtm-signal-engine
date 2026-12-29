"""Connection request, intro and follow-ups on LinkedIn, sent only after you approve the exact text.

    python -m engine.linkedin_sequence demo
    python -m engine.linkedin_sequence add --in data/routed/qualified.csv
    python -m engine.linkedin_sequence draft                # writes data/linkedin_batch.csv
        (open it, put yes / no / stop in the approve column, edit any text, save)
    python -m engine.linkedin_sequence approve
    python -m engine.linkedin_sequence send                 # shows what would go out
    python -m engine.linkedin_sequence send --live          # sends it through PhantomBuster
    python -m engine.linkedin_sequence sync                 # reads accepted requests and replies
    python -m engine.linkedin_sequence status               # writes data/linkedin_status.csv

A reply stops the sequence for that person. If it is unclear whether something was sent, it is
never sent again until you say what happened (`resolve`).
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

from classifier.config import DEFAULT_PROFILE, ProfileError, profile, use_profile

from . import common
from .common import profile_identity, settings
from .phantombuster import NotLaunched, PhantomBuster, Unknown

DEFAULTS = {
    "min_score": 0, "daily_connects": 15, "weekly_connects": 80, "daily_messages": 25, "hours": [9, 17],
    "weekdays_only": True, "seconds_between": 60, "approval_valid_days": 3, "reply_check_max_age_hours": 24,
    "give_up_after_days": 21, "connect_note": "", "messages": [],
}
PB_DEFAULTS = {"connect_agent": "", "message_agent": "", "connections_agent": "", "inbox_agent": "",
               "profile_field": "spreadsheetUrl", "message_field": "message",
               "from_me_field": "isLastMessageFromMe", "last_message_field": "message"}
FIELDS = ("first_name", "name", "title", "company", "topic", "offer", "seller")
NOTE_LIMIT, MESSAGE_LIMIT = 300, 8000
STALE_SENDING = timedelta(minutes=30)
BATCH_COLUMNS = ["approve", "id", "name", "title", "company", "step", "text", "linkedin_url", "why"]

# Person status: new -> invited -> connected -> done, or replied / stopped / check (a human must look).
# Message status: draft -> approved -> sending -> sent, or failed / uncertain / cancelled.
# Step 0 is the connection request; steps 1..n are the profile's messages.
SCHEMA = """
CREATE TABLE IF NOT EXISTS people (
  id INTEGER PRIMARY KEY, url TEXT UNIQUE, member_id TEXT UNIQUE, lead TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'new', reason TEXT, added_at TEXT NOT NULL, connected_at TEXT, reply TEXT, replied_at TEXT,
  seen_text TEXT);          -- the inbox message you already dealt with, so resuming someone sticks
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, person_id INTEGER NOT NULL REFERENCES people(id), step INTEGER NOT NULL,
  text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'draft', approved_at TEXT, sent_at TEXT, run_id TEXT, note TEXT);
-- The database itself refuses a second live copy of the same step.
CREATE UNIQUE INDEX IF NOT EXISTS one_per_step ON messages(person_id, step) WHERE status NOT IN ('cancelled', 'failed');
CREATE TABLE IF NOT EXISTS checks (kind TEXT PRIMARY KEY, at TEXT NOT NULL);
"""


def _utc(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat(timespec="seconds")


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _texts(value) -> list[str]:
    return [value] if isinstance(value, str) else list(value)


def check_settings(cfg: dict) -> None:
    """Catch template mistakes before anyone is contacted."""
    for i, text in [(0, t) for t in _texts(cfg["connect_note"])] + [
            (n, t) for n, m in enumerate(cfg["messages"], 1) for t in _texts(m["text"])]:
        unknown = set(re.findall(r"\{([^{}]*)\}", text)) - set(FIELDS)
        if unknown:
            raise ProfileError(f"linkedin_sequence step {i}: unknown merge field {sorted(unknown)}; use {list(FIELDS)}")
    if not cfg["messages"]:
        raise ProfileError("linkedin_sequence.messages is empty")
    if cfg["hours"][0] >= cfg["hours"][1]:
        raise ProfileError("linkedin_sequence.hours must be [start, end]")


# ── people ───────────────────────────────────────────────────────────────────

def add(db, leads: list[dict], dnc: common.DoNotContact, now: datetime) -> Counter:
    cfg, counts = settings("linkedin_sequence", DEFAULTS), Counter()
    for lead in leads:
        member, url = profile_identity(lead.get("linkedin_url"))
        try:
            low = lead.get("score") is not None and float(lead["score"]) < cfg["min_score"]
        except ValueError:
            low = False
        if not (member or url):
            counts["no_linkedin_profile"] += 1
        elif dnc.reason(lead):
            counts["do_not_contact"] += 1
        elif low:
            counts["below_min_score"] += 1
        elif _find(db, {url or member}):
            counts["already_added"] += 1
        else:
            db.execute("INSERT INTO people (url, member_id, lead, added_at) VALUES (?, ?, ?, ?)",
                       (url, member, json.dumps(lead), _utc(now)))
            counts["added"] += 1
    db.commit()
    return counts


def _find(db, identities: set[str]) -> list:
    marks = ",".join("?" * len(identities))
    return db.execute(f"SELECT * FROM people WHERE url IN ({marks}) OR member_id IN ({marks})",
                      [*identities, *identities]).fetchall()


def _link(person) -> str:
    return f"https://www.{person['url']}" if person["url"] else f"https://www.linkedin.com/in/{person['member_id']}"


def set_status(db, person_id: int, status: str, reason: str | None = None, **extra) -> None:
    """Change a person's status. Anything not yet sent is cancelled unless they are still in the sequence."""
    cols = "".join(f", {k} = ?" for k in extra)
    db.execute(f"UPDATE people SET status = ?, reason = ?{cols} WHERE id = ?", (status, reason, *extra.values(), person_id))
    if status not in ("new", "invited", "connected"):
        db.execute("UPDATE messages SET status = 'cancelled', note = ? WHERE person_id = ? AND status IN ('draft', 'approved')",
                   (reason or status, person_id))
    db.commit()


def _position(db, person) -> str:
    """Where someone belongs in the sequence, from what has really happened."""
    if person["connected_at"]:
        return "connected"
    sent = db.execute("SELECT 1 FROM messages WHERE person_id = ? AND step = 0 AND status = 'sent'", (person["id"],))
    return "invited" if sent.fetchone() else "new"


# ── drafting and approval ────────────────────────────────────────────────────

def render(texts, lead: dict) -> str | None:
    """The first text whose merge fields can all be filled in, or None."""
    seller = profile()["seller"]
    values = {**{k: lead.get(k) for k in FIELDS}, "offer": seller.get("offer"), "seller": seller.get("company")}
    values["first_name"] = values["first_name"] or (lead.get("name") or "").split(" ")[0]
    for text in _texts(texts):
        if all(values.get(f) for f in re.findall(r"\{(\w+)\}", text)):
            return re.sub(r"\{(\w+)\}", lambda m: str(values[m.group(1)]), text)
    return None


def next_step(db, person, cfg: dict, now: datetime) -> int | None:
    """The step this person is due for right now, or None."""
    if person["status"] == "new":
        return 0
    if person["status"] != "connected":
        return None
    last = db.execute("SELECT MAX(step) AS step, MAX(sent_at) AS at FROM messages WHERE person_id = ? "
                      "AND status = 'sent' AND step > 0", (person["id"],)).fetchone()
    step = (last["step"] or 0) + 1
    if step > len(cfg["messages"]):
        return None
    since = _when(last["at"] or person["connected_at"])
    return step if now - since >= timedelta(days=cfg["messages"][step - 1]["after_days"]) else None


def room(db, cfg: dict, now: datetime) -> dict:
    """How many more requests and messages today's limits allow. Uncertain sends count as sent."""
    midnight = _utc(now.replace(hour=0, minute=0, second=0, microsecond=0))
    def used(kind, since):
        return db.execute(f"SELECT COUNT(*) FROM messages WHERE step {kind} 0 AND sent_at >= ? "
                          "AND status IN ('sending', 'sent', 'uncertain')", (since,)).fetchone()[0]
    return {"connect": max(0, min(cfg["daily_connects"] - used("=", midnight),
                                  cfg["weekly_connects"] - used("=", _utc(now - timedelta(days=7))))),
            "message": max(0, cfg["daily_messages"] - used(">", midnight))}


def draft(db, dnc: common.DoNotContact, now: datetime) -> tuple[list[dict], Counter]:
    """Replace unapproved drafts with fresh ones for everyone due, up to today's limits."""
    cfg, counts, rows = settings("linkedin_sequence", DEFAULTS), Counter(), []
    db.execute("DELETE FROM messages WHERE status = 'draft'")
    old = _utc(now - timedelta(days=cfg["approval_valid_days"]))
    counts["approvals_expired"] = db.execute("DELETE FROM messages WHERE status = 'approved' AND approved_at < ?", (old,)).rowcount
    for p in db.execute("SELECT * FROM people WHERE status = 'invited'").fetchall():
        sent = db.execute("SELECT sent_at FROM messages WHERE person_id = ? AND step = 0 AND status = 'sent'", (p["id"],)).fetchone()
        if sent and now - _when(sent["sent_at"]) > timedelta(days=cfg["give_up_after_days"]):
            set_status(db, p["id"], "stopped", "request not accepted")
            counts["gave_up"] += 1
    left = room(db, cfg, now)
    for m in db.execute("SELECT step FROM messages WHERE status = 'approved'"):
        left["message" if m["step"] else "connect"] -= 1
    due = [(p, json.loads(p["lead"]), next_step(db, p, cfg, now)) for p in db.execute("SELECT * FROM people").fetchall()]
    due = [(p, lead, step) for p, lead, step in due if step is not None]
    due.sort(key=lambda d: (d[2] == 0, -float(d[1].get("score") or 0), d[0]["id"]))     # conversations first, then best score
    for p, lead, step in due:
        if db.execute("SELECT 1 FROM messages WHERE person_id = ? AND step = ? "
                      "AND status NOT IN ('cancelled', 'failed')", (p["id"], step)).fetchone():
            continue                                     # already approved, or being sent right now
        if dnc.reason({**lead, "linkedin_url": _link(p), "member_id": p["member_id"]}):
            set_status(db, p["id"], "stopped", "do not contact")
            counts["do_not_contact"] += 1
            continue
        kind = "message" if step else "connect"
        if left[kind] <= 0:
            counts[f"{kind}s_waiting_for_limit"] += 1
            continue
        text = render(cfg["messages"][step - 1]["text"] if step else cfg["connect_note"], lead)
        if text is None or problem(step, text):
            counts["cannot_fill_template"] += 1
            print(f"  ! {lead.get('name') or _link(p)}: step {step} "
                  f"{'has an empty merge field' if text is None else problem(step, text)}", file=sys.stderr)
            continue
        left[kind] -= 1
        new_id = db.execute("INSERT INTO messages (person_id, step, text) VALUES (?, ?, ?)", (p["id"], step, text)).lastrowid
        rows.append({"approve": "", "id": new_id, "name": lead.get("name"), "title": lead.get("title"),
                     "company": lead.get("company"), "step": f"message {step}" if step else "connection request",
                     "text": text, "linkedin_url": _link(p), "why": lead.get("why")})
        counts["drafted"] += 1
    db.commit()
    return rows, counts


def problem(step: int, text: str) -> str | None:
    if step and not text.strip():
        return "is empty"
    if re.search(r"\{\w*\}", text):
        return "still has an unfilled {field}"
    limit = MESSAGE_LIMIT if step else NOTE_LIMIT
    return f"is over {limit} characters" if len(text) > limit else None


def approve(db, rows: list[dict], dnc: common.DoNotContact, now: datetime) -> tuple[Counter, list[str]]:
    """Apply the approve column: yes sends this exact text, no skips it for now, stop never contacts them."""
    counts, problems = Counter(), []
    for row in rows:
        answer = (row.get("approve") or "").strip().lower()
        if not answer:
            counts["left_blank"] += 1
            continue
        m = db.execute("SELECT m.*, p.lead, p.url, p.member_id FROM messages m JOIN people p ON p.id = m.person_id "
                       "WHERE m.id = ? AND m.status = 'draft'", (str(row.get("id") or "").strip(),)).fetchone()
        who = f"row {row.get('id')} ({row.get('name')})"
        if not m:
            problems.append(f"{who}: not a current draft; run draft again")
        elif answer in ("yes", "y", "approve", "approved"):
            text = common.unguard(row.get("text") or "").replace("\r\n", "\n").strip()
            if bad := problem(m["step"], text):
                problems.append(f"{who}: text {bad}")
                continue
            db.execute("UPDATE messages SET status = 'approved', text = ?, approved_at = ? WHERE id = ?", (text, _utc(now), m["id"]))
            counts["approved"] += 1
        elif answer in ("no", "n", "skip"):
            db.execute("DELETE FROM messages WHERE id = ?", (m["id"],))
            counts["skipped"] += 1
        elif answer == "stop":
            dnc.add({**json.loads(m["lead"]), "linkedin_url": _link(m)}, "stopped by you")
            set_status(db, m["person_id"], "stopped", "stopped by you")
            counts["stopped"] += 1
        else:
            problems.append(f"{who}: '{answer}' is not yes, no or stop")
    db.commit()
    return counts, problems


# ── sending ──────────────────────────────────────────────────────────────────

def outside_hours(cfg: dict, now: datetime) -> bool:
    return not cfg["hours"][0] <= now.hour < cfg["hours"][1] or (cfg["weekdays_only"] and now.weekday() >= 5)


def replies_are_fresh(db, cfg: dict, now: datetime) -> bool:
    row = db.execute("SELECT at FROM checks WHERE kind = 'replies'").fetchone()
    return bool(row) and now - _when(row["at"]) <= timedelta(hours=cfg["reply_check_max_age_hours"])


def sendable(db, dnc: common.DoNotContact, now: datetime) -> tuple[list, Counter]:
    """Approved messages that may go out right now, re-checked against everything that could have changed."""
    cfg, held, ok = settings("linkedin_sequence", DEFAULTS), Counter(), []
    left, fresh = room(db, cfg, now), replies_are_fresh(db, cfg, now)
    old = _utc(now - timedelta(days=cfg["approval_valid_days"]))
    rows = db.execute("SELECT * FROM messages WHERE status = 'approved' ORDER BY step = 0, id").fetchall()
    for m in rows:
        p = db.execute("SELECT * FROM people WHERE id = ?", (m["person_id"],)).fetchone()
        lead, kind = json.loads(p["lead"]), "message" if m["step"] else "connect"
        if outside_hours(cfg, now):
            held["outside_hours"] += 1
        elif m["approved_at"] < old:
            held["approval_expired"] += 1
        elif next_step(db, p, cfg, now) != m["step"]:
            held["no_longer_due"] += 1
        elif dnc.reason({**lead, "linkedin_url": _link(p), "member_id": p["member_id"]}):
            held["do_not_contact"] += 1
        elif m["step"] and not fresh:
            held["replies_not_checked_recently"] += 1
        elif left[kind] <= 0:
            held["over_limit"] += 1
        else:
            left[kind] -= 1
            ok.append((m, p, lead))
    return ok, held


def send(db, client, dnc: common.DoNotContact, clock, pause=time.sleep) -> tuple[Counter, list[str]]:
    """Send approved messages one at a time. Stops at the first sign that something is wrong."""
    cfg, pb, counts, problems = settings("linkedin_sequence", DEFAULTS), settings("phantombuster", PB_DEFAULTS), Counter(), []
    stale = _utc(clock() - STALE_SENDING)
    for m in db.execute("SELECT * FROM messages WHERE status = 'sending' AND sent_at < ?", (stale,)).fetchall():
        _unsure(db, m, "the program stopped while sending this")
        problems.append(f"message {m['id']}: an earlier run stopped while sending it; check LinkedIn, then use resolve")
    while True:
        ok, held = sendable(db, dnc, clock())          # re-checked every time: limits, hours, opt-outs
        if not ok:
            counts |= {f"held_{k}": v for k, v in held.items()}
            return counts, problems
        if counts["sent"]:
            pause(cfg["seconds_between"])
        m, p, lead = ok[0]
        who = lead.get("name") or _link(p)
        # Recorded before the call, so a crash can never lead to a second copy.
        claimed = db.execute("UPDATE messages SET status = 'sending', sent_at = ? WHERE id = ? AND status = 'approved'",
                             (_utc(clock()), m["id"])).rowcount
        db.commit()
        if not claimed:
            continue
        try:
            run_id = client.launch(pb["message_agent"] if m["step"] else pb["connect_agent"],
                                   {pb["profile_field"]: _link(p), pb["message_field"]: m["text"]})
            db.execute("UPDATE messages SET run_id = ? WHERE id = ?", (run_id, m["id"]))
            db.commit()
            clean, rows = client.wait(run_id)
        except NotLaunched as exc:
            db.execute("UPDATE messages SET status = 'approved', sent_at = NULL WHERE id = ?", (m["id"],))
            db.commit()
            return counts, problems + [f"{exc}. Nothing was sent to {who}; stopped here"]
        except Unknown as exc:
            _unsure(db, m, str(exc))
            return counts, problems + [f"{who}: {exc}. Check LinkedIn, then use resolve. Stopped here"]
        mine = [r for r in rows if {i for i in _identities(r)} & {p["url"], p["member_id"]}]
        error = next((str(r["error"]) for r in mine if r.get("error")), None)
        if clean and mine and not error:
            db.execute("UPDATE messages SET status = 'sent' WHERE id = ?", (m["id"],))
            db.commit()
            set_status(db, p["id"], "done" if m["step"] == len(cfg["messages"]) else "connected" if m["step"] else "invited")
            counts["sent"] += 1
        elif error:
            db.execute("UPDATE messages SET status = 'failed', note = ? WHERE id = ?", (error[:300], m["id"]))
            set_status(db, p["id"], "check", f"Phantom error: {error[:300]}")
            counts["failed"] += 1
            problems.append(f"{who}: {error[:300]}")
            if counts["failed"] >= 2:
                return counts, problems + ["Two failures: stopped here"]
        else:
            _unsure(db, m, "the Phantom finished without confirming this person")
            return counts, problems + [f"{who}: the Phantom did not confirm it. Check LinkedIn, then use resolve. Stopped here"]


def _unsure(db, message, why: str) -> None:
    db.execute("UPDATE messages SET status = 'uncertain', note = ? WHERE id = ?", (why, message["id"]))
    set_status(db, message["person_id"], "check", f"message {message['id']} may have been sent: {why}")


def resolve(db, message_id: int, was_sent: bool) -> str:
    m = db.execute("SELECT * FROM messages WHERE id = ? AND status IN ('uncertain', 'failed')", (message_id,)).fetchone()
    if not m:
        return f"message {message_id} is not waiting for an answer"
    db.execute("UPDATE messages SET status = ? WHERE id = ?", ("sent" if was_sent else "cancelled", message_id))
    p = db.execute("SELECT * FROM people WHERE id = ?", (m["person_id"],)).fetchone()
    done = was_sent and m["step"] >= len(settings("linkedin_sequence", DEFAULTS)["messages"])
    set_status(db, p["id"], "done" if done else _position(db, p))
    return f"message {message_id}: recorded as {'sent' if was_sent else 'not sent'}"


# ── reading back from LinkedIn ───────────────────────────────────────────────

def _identities(value) -> set[str]:
    """Every LinkedIn person named anywhere in a result row, whatever the Phantom calls the column."""
    if isinstance(value, dict):
        return set().union(*(_identities(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_identities(v) for v in value))
    return {i for i in profile_identity(value) if i} if isinstance(value, str) and "/in/" in value else set()


def record_connections(db, rows: list[dict], when: datetime) -> int:
    n = 0
    for p in _find_all(db, rows):
        if not p["connected_at"]:
            db.execute("UPDATE people SET connected_at = ? WHERE id = ?", (_utc(when), p["id"]))
            if p["status"] in ("new", "invited") or p["reason"] == "request not accepted":
                set_status(db, p["id"], "connected")
                # A connection request approved before we knew they are already connected is pointless now.
                db.execute("DELETE FROM messages WHERE person_id = ? AND step = 0 AND status IN ('draft', 'approved')", (p["id"],))
            n += 1
    db.commit()
    return n


def record_replies(db, rows: list[dict], when: datetime) -> Counter:
    """Stop the sequence for anyone who wrote back. When a row is unclear, pause that person."""
    pb, counts = settings("phantombuster", PB_DEFAULTS), Counter()
    squash = lambda s: re.sub(r"\W+", "", s or "").lower()[:60]
    for row in rows:
        last, from_me = str(row.get(pb["last_message_field"]) or ""), str(row.get(pb["from_me_field"], "")).lower()
        for p in _find_all(db, [row]):
            if p["status"] in ("replied", "stopped") or (last and p["seen_text"] == squash(last)):
                continue
            if from_me in ("false", "0", "no"):
                set_status(db, p["id"], "replied", None, reply=last, replied_at=_utc(when), seen_text=squash(last))
                counts["replied"] += 1
            elif from_me not in ("true", "1", "yes"):
                set_status(db, p["id"], "check", "in your inbox, but the export does not say who wrote last",
                           seen_text=squash(last))
                counts["unclear"] += 1
            elif last:
                ours = [squash(m["text"]) for m in db.execute(
                    "SELECT text FROM messages WHERE person_id = ? AND status IN ('sending', 'sent', 'uncertain')", (p["id"],))]
                if not any(o and (o.startswith(squash(last)) or squash(last).startswith(o)) for o in ours):
                    set_status(db, p["id"], "check", "someone wrote to them outside this tool", seen_text=squash(last))
                    counts["written_to_by_hand"] += 1
    db.execute("INSERT OR REPLACE INTO checks (kind, at) VALUES ('replies', ?)", (_utc(when),))
    db.commit()
    return counts


def _find_all(db, rows: list[dict]) -> list:
    found, ids = {}, sorted(_identities(rows))
    for i in range(0, len(ids), 400):
        found |= {p["id"]: p for p in _find(db, set(ids[i:i + 400]))}
    return list(found.values())


def status_rows(db, cfg: dict) -> tuple[list[str], list[dict]]:
    steps = ["connect_sent"] + [f"message_{i}_sent" for i in range(1, len(cfg["messages"]) + 1)]
    columns = ["name", "company", "status", "reason", "connected_at", *steps, "replied_at", "reply", "email", "linkedin_url"]
    rows = []
    for p in db.execute("SELECT * FROM people ORDER BY id").fetchall():
        lead = json.loads(p["lead"])
        row = {**lead, **dict(p), "linkedin_url": _link(p)}
        for m in db.execute("SELECT step, sent_at FROM messages WHERE person_id = ? AND status = 'sent'", (p["id"],)):
            if m["step"] < len(steps):
                row[steps[m["step"]]] = m["sent_at"]
        rows.append(row)
    return columns, rows


# ── command line ─────────────────────────────────────────────────────────────

def read_rows(path) -> list[dict]:
    try:
        with Path(path).open(newline="", encoding="utf-8-sig") as fh:
            return list(csv.DictReader(fh))
    except UnicodeDecodeError:
        raise ValueError(f"{path}: save it as 'CSV UTF-8', or accents would be sent garbled") from None


def _demo() -> int:
    """Three made-up people over three weeks, with PhantomBuster replaced by a stand-in."""
    use_profile(DEFAULT_PROFILE)
    cfg, db, dnc = settings("linkedin_sequence", DEFAULTS), common.open_db(":memory:", SCHEMA), common.DoNotContact(os.devnull)
    now = [datetime(2026, 1, 5, 10, tzinfo=timezone.utc)]          # a Monday

    class Pretend:
        def launch(self, agent, extra):
            self.target = extra["spreadsheetUrl"]
            return "run"

        def wait(self, run_id):
            return True, [{"profileUrl": self.target}]

    print("added:", dict(add(db, common.read_leads(common.ROOT / "examples" / "linkedin_sequence_demo.csv"), dnc, now[0])))
    url = lambda slug: {"profileUrl": f"https://www.linkedin.com/in/{slug}"}
    while now[0] < datetime(2026, 2, 28, tzinfo=timezone.utc):
        day = now[0].strftime("%d %b")
        if day == "06 Jan":
            print(f"{day}  accepted:", record_connections(db, [url("priya-example-example"), url("marco-sample-example")], now[0]))
        inbox = [{**url("marco-sample-example"), "isLastMessageFromMe": "false", "message": "Sounds useful, tell me more."}] if day == "12 Jan" else []
        if record_replies(db, inbox, now[0]):
            print(f"{day}  Marco replied, so their sequence stops")
        if not outside_hours(cfg, now[0]):
            rows, _ = draft(db, dnc, now[0])
            approve(db, [{**r, "approve": "yes"} for r in rows], dnc, now[0])     # in real use, this is you
            for r in rows:
                print(f"{day}  {r['step']:<18} {r['name']}: {r['text'][:90] or '(no note)'}")
            send(db, Pretend(), dnc, lambda: now[0], pause=lambda s: None)
        now[0] += timedelta(days=1)
    print("\nend:", {json.loads(p["lead"])["name"]: p["status"] + (f" ({p['reason']})" if p["reason"] else "") for p in db.execute("SELECT * FROM people")})
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="engine.linkedin_sequence", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo", help="run on made-up data")
    batch, p = str(common.DATA_DIR / "linkedin_batch.csv"), {}
    for name, text in (("add", "add people from a lead CSV"), ("draft", "write today's batch for you to review"),
                       ("approve", "read your answers from the batch file"), ("send", "send approved messages"),
                       ("sync", "read accepted requests and replies"), ("resolve", "say whether an unclear message was sent"),
                       ("person", "stop or resume one person"), ("status", "write everyone's progress to a CSV")):
        p[name] = sub.add_parser(name, help=text)
        p[name].add_argument("--profile", default=str(DEFAULT_PROFILE))
        p[name].add_argument("--db", default=str(common.DATA_DIR / "linkedin_sequence.db"))
    p["add"].add_argument("--in", dest="leads", required=True)
    p["draft"].add_argument("--batch", default=batch)
    p["approve"].add_argument("--batch", default=batch)
    p["send"].add_argument("--live", action="store_true", help="really send; without it, only show")
    p["sync"].add_argument("--connections", help="a CSV export instead of PhantomBuster")
    p["sync"].add_argument("--inbox", help="a CSV export instead of PhantomBuster")
    p["resolve"].add_argument("--id", type=int, required=True)
    p["resolve"].add_argument("--was", choices=["sent", "not-sent"], required=True)
    p["person"].add_argument("--url", required=True)
    p["person"].add_argument("--set", choices=["stop", "resume"], required=True)
    p["status"].add_argument("--out", default=str(common.DATA_DIR / "linkedin_status.csv"))
    args = ap.parse_args(argv)
    if args.cmd == "demo":
        return _demo()

    common.load_env()
    try:
        use_profile(args.profile)
        cfg = settings("linkedin_sequence", DEFAULTS)
        check_settings(cfg)
        return _run(args, cfg)
    except (ProfileError, ValueError, OSError) as exc:
        problem_text = type(exc).__name__ if isinstance(exc, requests.RequestException) else exc
        print(f"error: {problem_text}", file=sys.stderr)
        return 2


def _client() -> PhantomBuster:
    if not os.getenv("PHANTOMBUSTER_API_KEY"):
        raise ProfileError("set PHANTOMBUSTER_API_KEY in .env")
    return PhantomBuster(os.environ["PHANTOMBUSTER_API_KEY"])


def _run(args, cfg: dict) -> int:
    db, dnc, now, problems = common.open_db(args.db, SCHEMA), common.DoNotContact(), datetime.now().astimezone(), []
    pb = settings("phantombuster", PB_DEFAULTS)
    if args.cmd == "add":
        print(dict(add(db, common.read_leads(args.leads), dnc, now)))
    elif args.cmd == "draft":
        rows, counts = draft(db, dnc, now)
        common.write_csv(args.batch, BATCH_COLUMNS, rows)
        print(f"{dict(counts)}\nwrote {args.batch}. Put yes, no or stop in the approve column, then run approve")
    elif args.cmd == "approve":
        counts, problems = approve(db, read_rows(args.batch), dnc, now)
        print(dict(counts))
    elif args.cmd == "send":
        ok, held = sendable(db, dnc, now)
        for m, p, lead in ok:
            print(f"  {'message ' + str(m['step']) if m['step'] else 'connect'} -> {lead.get('name') or _link(p)}: {m['text'] or '(no note)'}")
        print(f"{len(ok)} ready; held back: {dict(held) or 'none'}")
        if not args.live or not ok:
            print("" if args.live else "nothing sent. Add --live to send these")
            return 0
        needed = {"message_agent" if m["step"] else "connect_agent" for m, _, _ in ok}
        if missing := [a for a in sorted(needed) if not pb[a]]:
            raise ProfileError(f"set phantombuster.{' and '.join(missing)} in the profile")
        counts, problems = send(db, _client(), dnc, lambda: datetime.now().astimezone())
        print(dict(counts))
    elif args.cmd == "sync":
        for kind, path, agent, record in (("connections", args.connections, pb["connections_agent"], record_connections),
                                          ("inbox", args.inbox, pb["inbox_agent"], record_replies)):
            if path:
                found = read_rows(path), datetime.fromtimestamp(Path(path).stat().st_mtime, timezone.utc)
            elif agent:
                try:
                    found = _client().latest(agent)
                except (requests.RequestException, ValueError, KeyError) as exc:
                    problems.append(f"{kind}: could not read PhantomBuster ({type(exc).__name__})")
                    continue
            else:
                problems.append(f"{kind}: not checked. Set phantombuster.{kind}_agent or pass --{kind}")
                continue
            if found is None:
                problems.append(f"{kind}: the Phantom has no successful run yet")
                continue
            result = record(db, *found)
            print(f"{kind} as of {found[1]:%Y-%m-%d %H:%M} UTC: {len(found[0])} rows, {dict(result) if isinstance(result, Counter) else f'{result} newly accepted'}")
    elif args.cmd == "resolve":
        print(resolve(db, args.id, args.was == "sent"))
    elif args.cmd == "person":
        found = _find(db, {i for i in profile_identity(args.url) if i} or {""})
        if not found:
            raise ValueError("that profile is not in the sequence")
        if args.set == "stop":
            dnc.add({**json.loads(found[0]["lead"]), "linkedin_url": _link(found[0])}, "stopped by you")
            set_status(db, found[0]["id"], "stopped", "stopped by you")
        elif db.execute("SELECT 1 FROM messages WHERE person_id = ? AND status = 'uncertain'", (found[0]["id"],)).fetchone():
            raise ValueError("a message to them may already have been sent; use resolve first")
        else:
            set_status(db, found[0]["id"], _position(db, found[0]))
        print("done")
    elif args.cmd == "status":
        columns, rows = status_rows(db, cfg)
        common.write_csv(args.out, columns, rows)
        print(f"{dict(Counter(r['status'] for r in rows))}\nwrote {args.out}")
        for m in db.execute("SELECT * FROM messages WHERE status = 'uncertain'"):
            problems.append(f"message {m['id']} may have been sent: {m['note']}. Check LinkedIn, then use resolve")
    for item in problems:
        print(f"  ! {item}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
