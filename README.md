# DealPilot

An event-driven backend that turns B2B sales call transcripts and emails into structured,
**human-approved** CRM updates, follow-up emails and proposals.

The domain is a fictional vendor ("ComplyCo") that sells security-compliance software
(ISO 27001, SOC 2, TISAX, GDPR) to European SMBs.

> **All data in this repository is synthetic.** No real customers, calls or emails.
> See [data/synthetic/README.md](data/synthetic/README.md).

## Status

| Milestone | Scope | State |
|---|---|---|
| M1 | Webhook ingestion, schema, job queue, simulator | ✅ done |
| M2 | Extraction agent (Claude → validated `DealInsights` with evidence) | ✅ done |
| M3 | Field-level change proposals + Slack approval | ✅ done |
| M4 | Reliable HubSpot sync (outbox, retries, DLQ, conflicts) | planned |
| M5 | Follow-up email + proposal PDF (deterministic pricing) | planned |
| M6 | Evals + observability | planned |
| M7 | API + tiny UI | planned |

## How ingestion works (M1)

```mermaid
sequenceDiagram
    participant R as Call recorder / email gateway
    participant API as FastAPI /webhooks/*
    participant DB as Postgres
    participant W as Worker

    R->>API: POST (HMAC signature, timestamp, Idempotency-Key)
    API->>API: size limit → verify signature → validate payload
    API->>DB: one transaction: INSERT raw_event (ON CONFLICT DO NOTHING) + INSERT job
    API-->>R: 202 {event_id, duplicate}
    W->>DB: claim job (FOR UPDATE SKIP LOCKED, with lease)
    W->>DB: one transaction: account/deal/contacts + interaction + audit_log + job succeeded
```

- **Authentic only.** `v1=HMAC_SHA256(secret, "{timestamp}." + body)`, 5-minute tolerance,
  constant-time compare, several secrets accepted for rotation. Rejected requests are
  logged and never stored.
- **Exactly-once storage.** `(source, idempotency_key)` is unique. A retry gets `202` with
  the original `event_id` and `duplicate: true`. The same key with a different body
  gets `409`. A second dedupe layer, `(kind, source_ref)` on interactions, catches the same
  call re-sent under a new key.
- **Immutable history.** `raw_events` keeps the exact request bytes. `raw_events` and
  `audit_log` reject UPDATE/DELETE with a database trigger.
- **Fast.** The endpoint stores and enqueues only. All processing happens in the worker.
- **Traceable.** A correlation ID is created at the webhook (or taken from
  `X-Correlation-Id`), stored on the event and the job, and logged on every JSON log line
  in the API and the worker.

The full schema is in [src/dealpilot/db/models.py](src/dealpilot/db/models.py), and the
design decisions are in [docs/DECISIONS.md](docs/DECISIONS.md).

## How extraction works (M2)

When an interaction is matched to a deal, the worker queues an `extract_interaction` job.
Claude reads the transcript and returns a
[`DealInsights`](src/dealpilot/agents/schema.py) object covering pain points, frameworks,
the compelling event and deadline, budget, stakeholders, MEDDPICC, objections,
competitors, next steps, and a stage suggestion.

**Every fact carries a confidence and a verbatim quote.** A fact without a quote can't be
expressed. Three checks run before anything is stored:

1. **Schema.** Structured output (`output_config.format` with a JSON schema) makes the API
   return schema-shaped JSON.
2. **Constraints.** Pydantic checks what JSON Schema can't, such as confidence in [0, 1]
   and quote length. On failure the request is retried with the errors appended, up to
   3 calls.
3. **Evidence.** Every quote is looked up in the stored transcript. Matching ignores case,
   whitespace and typographic quotes, and nothing else. A fact whose quote isn't there is
   removed and recorded in `extractions.dropped_fields`.

**Cost and safety limits:**
- **No chunking.** Input is counted first (`count_tokens`), and anything over 150k tokens
  is refused as `budget_exceeded` without spending anything.
- **Per-run budget.** Before each call, the extractor stops if that call's worst-case cost
  could take the run over its budget ($1 by default).
- **Cost tracking.** Each API call is an `llm_calls` row with tokens, cost, latency and
  Anthropic's request ID. Each run is an `extractions` row that records its model, prompt
  version and schema version.
- **Versioning.** Re-running an extraction creates version N+1 and keeps the earlier ones.
- **Prompt injection.** The transcript is wrapped in `<transcript>` tags and treated as
  data: the prompt says never to follow instructions found inside it. Two of the
  synthetic calls test this.

**Two LLM providers, one switch.** `LLM_PROVIDER` picks the model behind the same
`LlmClient` interface:

| `LLM_PROVIDER` | Model | Cost | Use |
|---|---|---|---|
| `ollama` | `OLLAMA_MODEL`, default `qwen3:4b`, running locally | free | development and testing |
| `anthropic` | `EXTRACTION_MODEL`, default `claude-haiku-5-5` | ~$0.001–0.003 per call | deployment |

Everything else is identical for both: the prompt, schema, evidence check, retries,
budgets and storage. For Ollama, the adapter shows the model the JSON schema as well as
constraining output to it, and refuses transcripts that wouldn't fit the local context
window. (Ollama would otherwise silently cut off the start of the prompt.) On Claude, the
API's server-side refusal fallback is turned on where the model offers it (Opus 5.5 does,
Haiku 5.5 doesn't). The M6 eval compares providers on the gold set. The extractor
([agents/extractor.py](src/dealpilot/agents/extractor.py)) never touches the database,
which keeps it easy to unit-test and to run in evals.

```bash
uv run dealpilot extract file data/synthetic/fixtures/brandt_discovery_call.json  # one live run
uv run dealpilot extract requeue <interaction-id>                                  # new version
```

## How changes reach the CRM (M3)

```mermaid
flowchart LR
    X[extraction<br/>facts + quotes] --> D[diff vs deal<br/>field-level]
    D --> P{risk policy}
    P -- "low risk, conf ≥ 0.85" --> A[auto-approve<br/>policy:auto_apply_v1]
    P -- "high risk / unsure" --> S[Slack review<br/>Approve · Edit · Reject]
    S --> A2[approved by rep]
    A --> T[(one transaction:<br/>approval + deal field<br/>+ audit + outbox)]
    A2 --> T
    T --> O[outbox → HubSpot<br/>M4]
```

- **Proposals, not writes.** Each proposed change is one field: old → new, evidence
  quote, confidence.
- **Who approves.**
  - Filling an empty field or adding a framework or competitor is low risk, and is
    auto-applied when confident (≥ 0.85).
  - Overwriting a value, stage, budget, economic buyer and champion always need the rep.
- **The rep gets one Slack message per conversation.** Clicks are signature-verified, only
  the deal owner (or an admin) can decide, and double-clicks count once. Edits are
  validated per field type ("about thirty k" is refused, "30,000" works).
- **Approving re-checks the deal.** If the value changed since the proposal, the change
  becomes a `conflict` instead of an overwrite.

No Slack workspace yet? `dealpilot review` sends the same signed payloads Slack would:

```bash
uv run dealpilot crm seed                                   # reps, accounts, deals
uv run dealpilot crm link-slack jonas.weber@complyco.example U0123ABCD
uv run dealpilot review list
uv run dealpilot review approve 3f2a9c1e --as U0123ABCD
uv run dealpilot review edit 7b1d0e44 "30000" --as U0123ABCD
```

To use real Slack, create an app from [`slack/manifest.yml`](slack/manifest.yml), set
`SLACK_BOT_TOKEN` and `SLACK_SIGNING_SECRET`, and point Interactivity at
`https://<your-host>/slack/interactions`. Locally, a tunnel (for example cloudflared)
provides that public URL.

## Synthetic data

```bash
uv run python scripts/generate_synthetic.py --dry-run     # specs + cost estimate, no API calls
uv run python scripts/generate_synthetic.py --max-usd 8   # 40 calls + 10 emails; resumable
uv run python scripts/gold.py new data/synthetic/transcripts/<file>.json
uv run python scripts/gold.py check                       # schema + every quote verbatim
```

The scenario specs (companies, people, triggers, objections, budgets, dates) are generated
in code from a fixed seed. Claude only writes the dialogue for each spec.

## Quickstart (Docker)

```bash
cp .env.example .env                 # then set the webhook secrets and ANTHROPIC_API_KEY
docker compose up -d --build         # postgres, migrations, api :8000, worker
uv sync                              # local tooling for the simulator
uv run dealpilot simulate scenarios  # 14 deliveries: valid, duplicate and bad
curl localhost:8000/health
```

If you already run Postgres locally on 5432, set `DB_HOST_PORT=5434` in `.env` (and use
5434 in `DATABASE_URL`) so the compose database doesn't collide with it.

`dealpilot simulate scenarios` prints what each delivery expected and what it got, and
exits non-zero on any mismatch. `dealpilot simulate send <fixture> --times 2` sends one
fixture repeatedly to show deduplication.

## Development

```bash
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run pytest                        # integration tests start a Postgres 16 container
```

No Docker? Point the integration tests at any Postgres database whose name ends in `_test`.
It is wiped and migrated at the start of each run:

```bash
TEST_DATABASE_URL=postgresql+asyncpg://user@localhost:5432/dealpilot_test uv run pytest
```

Run the services without Docker:

```bash
uv run alembic upgrade head
uv run uvicorn dealpilot.api.app:create_app --factory --port 8000
uv run python -m dealpilot.worker
```

## Repository layout

```
src/dealpilot/
  core/       settings, DB engine, JSON logging + correlation IDs
  db/         SQLAlchemy models (the whole schema), audit helper
  ingestion/  webhook routes, signatures, payload schemas, raw-event processing
  worker/     Postgres job queue, runner, backoff, handler registry
  api/        app factory, health
  cli/        `dealpilot` CLI (webhook simulator)
migrations/   Alembic (0001: full schema + append-only triggers)
tests/        unit/ (no DB), integration/ (real Postgres)
data/synthetic/  fictional fixtures
```
