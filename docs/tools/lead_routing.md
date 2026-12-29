# lead_routing

Merges lead lists (paid ads, Clay, `competitor_leads`), scores each person against your profile, and routes them.

```bash
python -m engine.lead_routing demo                                              # made-up data
python -m engine.lead_routing route --profile P --in clay=clay.csv --in paid_ads=ads.csv
python -m engine.lead_routing route --profile P --in clay=clay.csv --hubspot --slack
```

List the most trusted file first: it wins when files disagree. Each CSV needs an email or LinkedIn URL column; common header names are recognised.

| Route | Meaning |
|---|---|
| `qualified` | Fits, and scores at or above `qualified_at` |
| `nurture` | Fits, but scores lower |
| `retry_enrichment` | Data is missing. Fill it in (for example in Clay) and run again; after `max_enrichment_tries` days it goes to review |
| `review` | A human decides: unclear title, industry to confirm, or conflicting records |
| `disqualified` | Fails a hard rule; `why` says which |

One CSV per route is written to `data/routed/`. Settings are `routing` and `hubspot` in the profile.

**HubSpot** (`--hubspot`, needs `HUBSPOT_TOKEN`): syncs qualified and nurture leads that have an email. The token needs read and write scopes for contacts and companies. It fills blank fields only. People opted out in HubSpot are added to the do-not-contact list.

**Slack** (`--slack`, needs `SLACK_WEBHOOK_URL`): one message listing newly qualified leads. Each person is announced once.

**Limits:**
- Email checks cover form, disposable and personal domains. They cannot tell whether a mailbox exists.
- Clay leads come in as a CSV export. There is no hosted webhook, because that needs a server.
- It does not enrol anyone in a HubSpot sequence, because that sends email.
