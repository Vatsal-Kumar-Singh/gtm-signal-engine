# linkedin_sequence

Sends a connection request, an intro and follow-ups on LinkedIn through PhantomBuster. You approve every text first. A reply stops the sequence for that person.

```bash
python -m engine.linkedin_sequence demo                                      # made-up data, sends nothing
python -m engine.linkedin_sequence add     --profile P --in data/routed/qualified.csv
python -m engine.linkedin_sequence sync    --profile P                       # accepted requests and replies
python -m engine.linkedin_sequence draft   --profile P                       # writes data/linkedin_batch.csv
python -m engine.linkedin_sequence approve --profile P                       # after you fill in the approve column
python -m engine.linkedin_sequence send    --profile P                       # preview
python -m engine.linkedin_sequence send    --profile P --live                # sends
python -m engine.linkedin_sequence status  --profile P                       # writes data/linkedin_status.csv
```

In the batch file, `yes` sends that exact text (edit it first if you like), `no` skips it for now, and `stop` means never contact them. Save as **CSV UTF-8**.

`add` takes any CSV with a LinkedIn URL column.

## Setting up PhantomBuster

1. Create four Phantoms in PhantomBuster and connect your LinkedIn account there: send connection request, send message, export connections, export inbox.
2. Schedule the two exports to run at least daily. The inbox export must reach back to your last check, or older replies are missed.
3. Put the four agent ids in `phantombuster` in your profile, and `PHANTOMBUSTER_API_KEY` in `.env`.
4. Check the four field names in `phantombuster` against each Phantom's JSON input and output. **The defaults are unverified.**
5. Test with one person you know before anyone else.

No PhantomBuster for the exports? Use `sync --connections file.csv --inbox file.csv`.

## When something is unclear

Someone is paused with status `check` when:
- it is not certain a message was sent. Look on LinkedIn, then run `resolve --id N --was sent` or `--was not-sent`.
- you wrote to them yourself, or the inbox export does not say who wrote last. Then run `person --url URL --set resume` or `--set stop`.

## Limits

- LinkedIn's terms forbid automation, and accounts do get restricted. The daily limits lower that risk; they do not remove it.
- A reply that arrives after the last `sync` is not seen. Run `sync` right before `send`.
- LinkedIn cuts connection notes at 300 characters, and free accounts may get less.
