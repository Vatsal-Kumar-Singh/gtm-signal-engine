# Working on this repo

- Targeting lives in `profiles/*.yaml`, never in code. A new profile key needs an entry in `classifier/profile.schema.json`.
- `classifier/` decides if someone is a fit. `engine/` holds one module per standalone tool. Tools must not import each other; shared code goes in `engine/common.py`.
- Never commit real people. `data/` and `profiles/*.local.yaml` are gitignored. Tests, examples and evals use made-up names only.
- Never guess missing data: return `needs_review`.
- Anything that spends money, sends a message or writes to another system must be opt-in on the command line.
- Before a pull request: `python -m pytest tests -q` and `python evals/run_evals.py`.
