# competitor_leads

Finds people engaging with the LinkedIn posts of competitors and creators you name, checks them against your profile, and ranks them.

```bash
python -m engine.competitor_leads demo                                   # made-up data, free
python -m engine.competitor_leads capture --profile P --dry-run          # the plan and its cost ceiling
python -m engine.competitor_leads capture --profile P                    # spends Apify credit
python -m engine.competitor_leads leads --profile P --new-only           # free
```

Needs `APIFY_TOKEN` for `capture`. Settings are `sources`, `capture` and `scoring` in the profile.

**Output:** `data/leads.csv`, ranked, and `data/leads_review.csv` for anyone the rules could not decide on. Add `--sheet <id>` to update a Google Sheet too.

**Score:**
- Fit (60%): seniority, industry tier, and how certain the classification is. Company size, country and job title are hard rules.
- Engagement (40%): comments count more than reactions, repeats add up, and everything halves every 14 days.

The `why` column explains each score. A comment is a reason to look at someone, not proof they want to buy.

**Limits:**
- LinkedIn does not show when someone reacted. A reaction is dated by its post.
- Prices in the code are approximate and only plan a run. Apify enforces the ceiling.
- Reposts are not captured yet.
