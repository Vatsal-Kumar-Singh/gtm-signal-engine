# 4. Reply handling and lead nurturing

**Problem:** replies, form fills and meetings land in different places. Interested people wait, and people who said no keep getting messages.

**What it does:** sorts every reply, scores engagement, tells sales who is hot, and drafts the right next message.

```mermaid
flowchart TD
  I["Replies, forms, meetings, clicks (CSV)"] --> Q{"Is it a reply?"}
  Q -- no --> S["Score activity, fading over time"]
  Q -- yes --> B{"Rules sort it"}
  B -- unsubscribe --> X["Never contacted again, by any tool"]
  B -- "not relevant" --> Z["Closed"]
  B -- "out of office" --> W["Paused 7 days"]
  B -- "not now" --> L["Wait as long as they asked"]
  B -- interested --> S
  B -- unclear --> G["LLM, if switched on"]
  G -- "still unclear" --> H["A person decides"]
  S -- "interested or high score" --> SL["Slack: tell sales once"]
  S --> J["Pick the next message"]
  L --> J
  J --> A["A person approves the text"]
  A --> O["Outbox file"]
  S --> HS["HubSpot: status"]
  classDef service stroke-dasharray: 5 4
  classDef human stroke-width: 4px
  class G,SL,HS service
  class H,A human
```

Thick border: a person decides. Dashed border: an outside service, called only when you add its key.

## Demo

`python -m engine.nurture demo` runs on made-up people, with no keys:

```
  never contact again: Lena Placeholder (asked to stop)
status: {'engaged': 1, 'interested': 1, 'meeting': 1, 'not_now': 1, 'opted_out': 1, 'needs_you': 1, 'nurture': 1}
  hot     Nadia Demo: score 70
  hot     Priya Example: replied: interested
  you     #4 Omar Testcase: 'Interested, but not now. Who gave you my name?'
  draft   Nadia Demo [engaged]: Your request to Example Automation
  draft   Priya Example [interested]: Next step
  draft   Rita Fixture [meeting]: Our call on Tue 13 Jan, 10:00 (UTC+0000)
  draft   Ola Mock [nurture]: lead scoring
```

## Connections

| Service | Key | Used for | Without it |
|---|---|---|---|
| Gemini | `GEMINI_API_KEY` | Replies the rules cannot sort | A person decides |
| Slack | `SLACK_WEBHOOK_URL` and `--slack` | Hot leads | Printed list |
| HubSpot | `HUBSPOT_TOKEN` and `--hubspot` | Status on existing contacts | CSV file |

**Status:** built and tested against stand-ins that follow each service's documented format. Not yet run live. It does not send email: approved messages go to an outbox file. Events come in as CSV exports, not live feeds.

## Design choices

- **Unsubscribe is a rule, not an LLM guess.** It is checked first, it is permanent, and every tool respects it.
- **"Not interested right now, maybe next quarter" is not a no.** Mixed signals go to a person.
- **Status is worked out from the events each time**, so it cannot drift, and importing a file twice changes nothing.
- **Email opens barely count.** Mail apps open messages by themselves.

[Commands and settings](../tools/nurture.md) · [Code](../../engine/nurture.py) · [Tests](../../tests/test_nurture.py)
