# 2. Lead merging, scoring and routing

**Problem:** leads arrive from ads, Clay and LinkedIn in different formats, with duplicates and gaps. Sales gets the same person twice, or a lead nobody can contact.

**What it does:** turns several lists into one clean list, scores each person, and sends them down the right path.

```mermaid
flowchart TD
  I1["Paid ads CSV"] --> N
  I2["Clay CSV"] --> N
  I3["Competitor leads CSV"] --> N
  N["Clean: emails, domains, names"] --> M["Merge on LinkedIn profile or email"]
  M --> D{"On the do-not-contact list?"}
  D -- yes --> X["Dropped"]
  D -- no --> S["Score: fit, intent, tech stack, funding"]
  S --> R{"Route"}
  R --> Q["Qualified"]
  R --> U["Nurture"]
  R --> T["Retry enrichment"]
  R --> H["A person reviews"]
  R --> Z["Disqualified, with the reason"]
  T -. "filled in, run again" .-> N
  Q --> W["One owner per company"]
  U --> W
  W --> HS["HubSpot: fill blank fields only"]
  Q --> SL["Slack: announce once"]
  classDef service stroke-dasharray: 5 4
  classDef human stroke-width: 4px
  class HS,SL service
  class H human
```

Thick border: a person decides. Dashed border: an outside service, called only when you add its key.

## Demo

`python -m engine.lead_routing demo` runs on made-up people, with no keys:

```
qualified (2)
   95  Nadia Demo, Head of Growth at Tailspin Demo  -> Sam Rep
       fit 91%; intent 100%; uses HubSpot; funding: Series B
   70  Jonas Sample, VP Sales at Adatum Demo  -> Sam Rep
       fit 88%; none of your target tools; funding: Seed  [possible duplicate: same name and company]

nurture (1)
   44  Ola Mock, Marketing Coordinator and RevOps at Mockworks  -> Alex Rep
       fit 56%; none of your target tools; funding: Bootstrapped

retry_enrichment (2)
   81  Jonas Sample, VP Sales at Adatum Demo
...
```

## Connections

| Service | Key | Used for | Without it |
|---|---|---|---|
| HubSpot | `HUBSPOT_TOKEN` and `--hubspot` | Contacts, companies, owners | CSV per route |
| Slack | `SLACK_WEBHOOK_URL` and `--slack` | New qualified leads | Printed list |
| Gemini or OpenRouter | `GEMINI_API_KEY`, `OPENROUTER_API_KEY` | Unclear job titles | A person reviews them |

**Status:** built and tested against stand-ins that follow each service's documented format. Not yet run live. Clay comes in as a CSV export, not a live webhook.

## Design choices

- **Fill in the CRM, never overwrite it.** Contacts are read first, and only blank fields are written.
- **Merge only on proof.** The same name and company is flagged, not merged. One email on two profiles goes to a person.
- **Missing data does not lower a score.** Otherwise the ranking rewards well-researched leads over good ones.
- **Missing data has its own route**, with a limit on retries, instead of being guessed or thrown away.

[Commands and settings](../tools/lead_routing.md) · [Code](../../engine/lead_routing.py) · [Tests](../../tests/test_lead_routing.py)
