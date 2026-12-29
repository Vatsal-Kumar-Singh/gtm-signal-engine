# 3. LinkedIn outreach with approval

**Problem:** outreach tools send on autopilot. The costly mistakes are messaging someone twice, or chasing someone who already replied.

**What it does:** runs a connection request, an intro and four follow-ups. A person approves the exact text of each one, and any reply stops the sequence.

```mermaid
flowchart TD
  A["Add leads from any CSV"] --> D["Draft today's batch, within limits"]
  D --> H["A person marks each: yes, no or stop"]
  H --> C{"Check again: still due? opted out? limits? hours? replies checked in 24 hours?"}
  C -- no --> W["Held back"]
  C -- yes --> R["Record it as being sent"]
  R --> P["PhantomBuster sends"]
  P --> O{"Confirmed?"}
  O -- yes --> S["Sent, next step scheduled"]
  O -- unclear --> U["Paused until a person checks, never resent"]
  S --> Y["PhantomBuster: accepted requests and replies"]
  Y -- reply --> E["Sequence stops"]
  Y -- "no reply" --> D
  classDef service stroke-dasharray: 5 4
  classDef human stroke-width: 4px
  class P,Y service
  class H,U human
```

Thick border: a person decides. Dashed border: an outside service, called only when you add its key.

## Demo

`python -m engine.linkedin_sequence demo` simulates eight weeks with made-up people, with no keys (messages shortened here):

```
05 Jan  connection request Priya Example: (no note)
05 Jan  connection request Marco Sample: (no note)
05 Jan  connection request Lena Placeholder: (no note)
06 Jan  accepted: 2
07 Jan  message 1          Priya Example: Hi Priya, thanks for connecting. I saw you in 
07 Jan  message 1          Marco Sample: Hi Marco, thanks for connecting. What is taking
12 Jan  Marco replied, so their sequence stops
12 Jan  message 2          Priya Example: Hi Priya, one thing we hear a lot from people 
19 Jan  message 3          Priya Example: Hi Priya, in case it is useful: we do managed 
27 Jan  message 4          Priya Example: Hi Priya, would a 15-minute call be worthwhile
10 Feb  message 5          Priya Example: Hi Priya, I will leave it here. If this become

end: {'Priya Example': 'done', 'Marco Sample': 'replied', 'Lena Placeholder': 'stopped (
```

## Connections

| Service | Key | Used for | Without it |
|---|---|---|---|
| PhantomBuster | `PHANTOMBUSTER_API_KEY` and `--live` | Sending, and reading acceptances and replies | Drafting, approval and preview still work |

**Status:** built and tested against a stand-in that follows PhantomBuster's documented API. Not yet run live, and the field names each Phantom expects still need checking. LinkedIn's terms forbid automation, so this is a design demonstration first.

## Design choices

- **Write it down before sending.** A crash halfway can then never cause a second copy. The database also refuses a duplicate step.
- **"Unclear" is its own result.** A run can finish without confirming anything. Missing one message is better than sending it twice.
- **No reply check, no follow-up.** "Only if they have not replied" means nothing if nobody looked.
- **Approval is for the exact text**, it expires after three days, and everything is checked again at the moment of sending.

[Commands and settings](../tools/linkedin_sequence.md) · [Code](../../engine/linkedin_sequence.py) · [Tests](../../tests/test_linkedin_sequence.py)
