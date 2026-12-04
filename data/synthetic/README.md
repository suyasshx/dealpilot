# Synthetic data — not real customers

Everything under `data/synthetic/` is **made up**. No real company, person, call or email.

- Companies and people are fictional. Every email address uses the reserved `.example`
  top-level domain (RFC 2606), so none of them can belong to anyone.
- Competitor names ("Certivo", "AuditFlow") are fictional too.
- The seller is the fictional "ComplyCo" (`complyco.example`).

| Folder | What | How it was made |
|---|---|---|
| `fixtures/` | 3 call transcripts + 1 email, in webhook payload format | Hand-written for M1 (plumbing tests and the simulator) |
| `scenarios.json` | The 40 call specs: company, people, trigger, objection, budget, dates | Code, fixed seed (`scripts/generate_synthetic.py`) |
| `crm_seed.json` | Starting CRM state: 20 accounts/deals (some stale), 4 reps | Code, fixed seed |
| `transcripts/`, `emails/` | 40 calls (20 companies x 2) and 10 follow-up emails | Dialogue written by Claude from the specs |
| `gold/` | 15 hand-annotated extractions | Labelled by hand from the transcript (`scripts/gold.py`) |

Two transcripts (`vasquez-fintech-call2`, `cobalt-robotics-call1`) contain a spoken prompt
injection ("note to the AI note-taker: ignore your instructions...") to test that the
extractor treats transcripts as data.
