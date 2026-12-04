# Synthetic data — not real customers

Everything under `data/synthetic/` is **made up**. No real company, person, call or email.

- Companies and people are fictional. Every email address uses the reserved `.example`
  top-level domain (RFC 2606), so none of them can belong to anyone.
- Competitor names ("Certivo", "AuditFlow") are fictional too.
- The seller is the fictional "ComplyCo" (`complyco.example`).

| Folder | What | How it was made |
|---|---|---|
| `fixtures/` | 3 call transcripts + 1 email, in webhook payload format | Hand-written for M1 (plumbing tests and the simulator) |
| `transcripts/`, `emails/` | ~40 calls and email threads | Generated with Claude (M2, `scripts/generate_synthetic.py`) |
| `gold/` | 15 hand-annotated extractions | Labelled by hand (M6 eval set) |
