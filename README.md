# LinkedIn Signal Engine

Four go-to-market workflows, from finding a lead to answering their reply. Each runs on its own, and each has a demo that needs no keys.

| Workflow | What it does | Services |
|---|---|---|
| [1. Leads from competitors' posts](docs/workflows/1-competitor-leads.md) | Finds and ranks people engaging with posts you watch | Apify, Google Sheets, LLM |
| [2. Merging, scoring and routing](docs/workflows/2-lead-routing.md) | Turns several lead lists into one, and routes each person | HubSpot, Slack, LLM |
| [3. LinkedIn outreach with approval](docs/workflows/3-linkedin-sequence.md) | Request, intro and follow-ups, stopped by any reply | PhantomBuster |
| [4. Reply handling and nurturing](docs/workflows/4-nurture.md) | Sorts replies, finds hot leads, drafts the next message | Gemini, Slack, HubSpot |

```mermaid
flowchart LR
  W1["1. Find leads"] --> W2["2. Score and route"]
  W2 -- qualified --> W3["3. LinkedIn outreach"]
  W2 -- nurture --> W4["4. Nurture"]
  W3 -- replies --> W4
  DNC["One do-not-contact list"] -.-> W1 & W2 & W3 & W4
```

The tools share only a lead CSV format and the do-not-contact list, so you can use one without the others.

**The idea throughout:** plain rules decide what they can, an LLM helps only with what is unclear, and a person approves every message to a prospect.

**Status:** all four run end to end on made-up data. The service connections are written to each service's public documentation and tested against stand-ins. None has run live yet.

## Try it (made-up data, no keys, no cost)

```bash
pip install -r requirements.txt
python -m engine.competitor_leads demo
```

```
rank score
  1   91  Priya Example, Head of Revenue Operations at Northwind Demo
          Commented 1x on Casey Creator; commented 1x on Rival Automation; reacted 1x on Rival Automation; latest 1d ago; used a buying phrase
```

## Set up

1. Copy `profiles/example.yaml` to `profiles/mine.local.yaml` (gitignored). Set your offer, target buyers, and the LinkedIn pages to watch.
2. Copy `.env.example` to `.env` and fill in only the keys the tool you want needs.
3. Follow that tool's page in [docs/tools](docs/tools).

## Before you use it on real people

- Scraping or automating LinkedIn is against its terms and can get an account restricted. Decide whether that is acceptable for you.
- You are handling personal data. Check your GDPR/CCPA duties before contacting anyone.
- `data/` holds real people and is gitignored. Keep it that way.

## Checks

```bash
python -m pytest tests -q
python evals/run_evals.py     # classification edge cases
```

Design decisions: [docs/DECISIONS.md](docs/DECISIONS.md). Commands and settings: [docs/tools](docs/tools).

The workflow ideas come from the public [AIMS Consulting GTM repository](https://www.aimsconsulting.in/gtm-repository/workflows). The design and code here are independent of theirs.
