# nurture

Sorts replies, scores engagement, and drafts the next message for each person. You approve each one.

```bash
python -m engine.nurture demo                                                 # made-up data
python -m engine.nurture import  --profile P --in forms.csv --kind form_fill
python -m engine.nurture import  --profile P --in data/linkedin_status.csv --kind reply
python -m engine.nurture run     --profile P                                  # writes data/nurture/
python -m engine.nurture approve --profile P                                  # after you fill in the approve column
```

Run it daily. Importing the same file twice is safe.

## Input

Any CSV with an email or LinkedIn URL. Use a `kind` column, or `--kind` for the whole file:

`reply`, `lead`, `form_fill`, `meeting_booked` (needs `meeting_at`), `meeting_cancelled`, `meeting_attended`, `meeting_no_show`, `unsubscribe`, `email_open`, `email_click`, `page_visit`, `pricing_visit`

Optional columns: `at` (when, as 2026-01-31T14:00+00:00), `text`, `name`, `company`, `topic`.

## What happens

| Reply | Result |
|---|---|
| Interested | Listed as hot, with a draft answer |
| Not now | Waits as long as they asked (60 days if they did not say), then a re-engagement draft |
| Not relevant | Closed until they come back themselves |
| Out of office | Paused for 7 days |
| Unsubscribe | On the do-not-contact list for every tool, for good |
| Unclear | In `review.csv`. Decide with `label --id N --as interested` |

Any reply ends the running journey. Forms, meetings, no-shows and imported leads start journeys of their own, set in `nurture` in the profile.

`approve` writes approved messages to `data/nurture/outbox-<time>.csv`. **Nothing is sent**: send them yourself or load the file into your mail tool.

## Optional

- `run --slack` tells sales about interested replies and high scores, once each. It includes part of the reply.
- `run --hubspot` writes the status to your own HubSpot property (`hubspot_status_property`), on contacts that already exist.
- `JUDGE_MODE=gemini` lets Gemini sort the unclear replies. The reply text goes to Google, with emails, links and phone numbers removed.

## Limits

- Rules cover English only. Other languages go to review.
- There is no live feed from HubSpot, forms or calendars: import their CSV exports.
- Email opens are nearly worthless as a signal, because mail apps open messages by themselves. They score 1 point.
- Marketing email usually must include your postal address and a way to opt out. Add the address to `email_footer`.
