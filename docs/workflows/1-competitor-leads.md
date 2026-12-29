# 1. Leads from competitors' posts

**Problem:** people who comment on a competitor's posts already care about the topic, but finding the few worth contacting by hand takes hours.

**What it does:** watches the LinkedIn posts you choose, checks everyone who engages against your target customer, and ranks them with a reason.

```mermaid
flowchart TD
  P["Your profile: who you sell to, which pages to watch"] --> A
  A["Apify: recent posts"] --> F{"New activity since last run?"}
  F -- no --> S["Skip, spend nothing"]
  F -- yes --> C["Apify: comments and reactions"]
  C --> M["Merge duplicates of one person"]
  M --> E["Apify: company size and industry"]
  E --> R{"Rules: size, country, role, industry"}
  R -- "clear yes" --> K["Score: 60% fit, 40% engagement"]
  R -- "clear no" --> X["Out, with the reason"]
  R -- "unclear title" --> L["LLM judge, if switched on"]
  L --> K
  L --> H["A person reviews"]
  R -- "data missing" --> H
  K --> O["Ranked CSV"]
  K --> G["Google Sheet"]
  classDef service stroke-dasharray: 5 4
  classDef human stroke-width: 4px
  class A,C,E,L,G service
  class H,P human
```

Thick border: a person decides. Dashed border: an outside service, called only when you add its key.

## Demo

`python -m engine.competitor_leads demo` runs on made-up people, with no keys:

```
 rank score
    1   91  Priya Example, Head of Revenue Operations at Northwind Demo
            Commented 1x on Casey Creator; commented 1x on Rival Automation; reacted 1x on Rival Automation; latest 1d ago; used a buying phrase
    2   79  Marco Sample, VP Sales at Contoso Demo
            Reacted 1x on Casey Creator; commented 1x on Rival Automation; latest 3d ago
    3   72  Lena Placeholder, Growth Lead at Fabrikam Demo
            Commented 1x on Casey Creator; latest 1d ago; used a buying phrase

 for a human to check:
       Fred Founder: unclear job title: Founder
       Omar Testcase: Employee count missing
```

## Connections

| Service | Key | Used for | Without it |
|---|---|---|---|
| Apify | `APIFY_TOKEN` | Posts, comments, reactions, company data | Demo only |
| Google Sheets | `GOOGLE_SHEETS_CREDS` | Sharing the list | CSV file |
| Gemini or OpenRouter | `GEMINI_API_KEY`, `OPENROUTER_API_KEY` | Unclear job titles | A person reviews them |

**Status:** built and tested against stand-ins that follow each service's documented format. Not yet run live.

## Design choices

- **Rules first, LLM last.** Most people are decided by plain, testable rules. The LLM sees only unclear titles and may say it does not know.
- **A cost ceiling on every run.** Apify is told the maximum, and posts without new activity are not scraped again.
- **One person, two URLs.** LinkedIn returns two URL forms for the same person. Matching on URL alone splits one strong lead into two weak ones.
- **A failed scrape is not "nobody engaged".** Incomplete runs are reported and retried.

[Commands and settings](../tools/competitor_leads.md) · [Code](../../engine/competitor_leads.py) · [Tests](../../tests/test_competitor_leads.py)
