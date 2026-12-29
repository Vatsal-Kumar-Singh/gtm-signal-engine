# Design decisions

**One profile file holds all targeting.** Rules, thresholds, sources and the LLM prompt all read from it, so changing market means editing one file. It is validated on load, and a misspelled key is an error.

**Rules first, LLM last.** Size, country, exclusions and clear job titles are plain code. An LLM sees only unclear titles, is off by default, and may abstain. Missing data goes to a human, never to a guess.

**Tools are separate.** Each has its own command and its own state file in `data/`. They share a lead CSV format and one do-not-contact list, because an opt-out has to count everywhere.

**People are matched on LinkedIn member id as well as URL.** LinkedIn returns two URL forms for the same person. Matching on URL alone splits one engaged lead into two weak ones.

**Nothing is marked delivered until it is.** A lead stops being "new" only after the file is written and, if used, the Sheet accepts it.

**A failed scrape is never read as "nobody engaged".** Incomplete runs are reported, exit non-zero, and are retried next time.

**n8n was removed.** The old workflow re-implemented the rules in JavaScript with one customer's values baked in. Any scheduler that can run a command works, including n8n's Execute Command node on a self-hosted instance.

**Two records merge only on a shared LinkedIn profile or email.** The same name and company is flagged, not merged. One email on two different profiles goes to a human.

**A missing signal is left out of a score, not counted as zero.** Otherwise the ranking would reward well-researched leads over good ones.

**HubSpot is filled in, never overwritten.** HubSpot cannot partially upsert by email, so contacts are read first and only blank fields are written. The exception is custom properties you map to this tool. Lifecycle stage is set on new contacts only.

**Nothing is sent without approval of the exact text.** Drafting, approving and sending are separate commands, and `send` only shows the messages unless `--live` is given.

**An unclear send is never repeated.** A message is recorded as being sent before PhantomBuster is called. If the result is unclear, that person is paused until you say what happened. The database also refuses a second live copy of a step. Missing one message is better than sending it twice.

**No reply check, no follow-up.** "Only if they have not replied" means nothing if nobody looked, so messages wait until replies were checked recently.

**PhantomBuster settings are added for one run only.** The saved LinkedIn session stays in PhantomBuster and this code never sees it.

**An unsubscribe is found by plain rules, before any LLM.** It is permanent and goes on the shared do-not-contact list. A reply with mixed signals waits for a human.

**A person's status is worked out from their events every time.** Nothing stores "where they are", so nothing can drift. Importing a file twice changes nothing.

**nurture hands over messages, it does not send them.** No email account is connected. Approved text goes to an outbox file.
