# DealPilot

An event-driven backend that turns B2B sales call transcripts and emails into structured,
**human-approved** CRM updates, follow-up emails and proposals.

The domain is a fictional vendor ("ComplyCo") that sells security-compliance software
(ISO 27001, SOC 2, TISAX, GDPR) to European SMBs.

![The deal page: the call with highlighted words, and in the margin next to them the changes that come from them](docs/images/deal-page.png)

This is a real answer of the small local model. It is 85% sure of a deadline on 28 February 2027,
but the words it points to say nothing about a date. Next to its evidence, a rep sees that at once.

> **All data in this repository is synthetic.** No real customers, calls or emails.
> See [data/synthetic/README.md](data/synthetic/README.md).

## Status

| Milestone | Scope | State |
|---|---|---|
| M1 | Webhook ingestion, schema, job queue, simulator | ✅ done |
| M2 | Extraction agent (Claude → validated `DealInsights` with evidence) | ✅ done |
| M3 | Field-level change proposals + Slack approval | ✅ done |
| M4 | Reliable two-way HubSpot sync (outbox, retries, DLQ, conflicts) | ✅ done |
| M5 | Follow-up email + proposal PDF (deterministic pricing) | ✅ done |
| M6 | Evals + observability | ✅ done |
| M7 | Web pages and JSON API, with a login | ✅ done |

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
- **Cost tracking.** Each API call of a finished run is an `llm_calls` row with tokens, cost,
  latency and Anthropic's request ID. Each run is an `extractions` row that records its model,
  prompt version and schema version.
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
Haiku 5.5 doesn't). How good the answers are is measured [below](#how-good-is-it-m6). The extractor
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
    P -- "high risk / unsure" --> S[Slack or web review<br/>Approve · Edit · Reject]
    S --> A2[approved by rep]
    A --> T[(one transaction:<br/>approval + deal field<br/>+ audit + outbox)]
    A2 --> T
    T --> O[outbox → HubSpot<br/>M4, below]
```

- **Proposals, not writes.** Each proposed change is one field: old → new, evidence
  quote, confidence.
- **Who approves.**
  - Filling an empty field or adding a framework or competitor is low risk, and is
    auto-applied when confident (≥ 0.85).
  - Overwriting a value, stage, budget, dates, economic buyer and champion always need the
    rep.
- **The rep gets one Slack message per conversation.** Clicks are signature-verified, only
  the deal owner (or an admin) can decide, and double-clicks count once. Edits are
  validated per field type ("about thirty k" is refused, "30,000" works).
- **Approving re-checks the deal.** If the value changed since the proposal, the change
  becomes a `conflict` instead of an overwrite.

No Slack workspace yet? Decide on the [web pages](#how-people-use-it-m7), or in the terminal:
`dealpilot review` sends the same signed payloads Slack would.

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

## How DealPilot and HubSpot stay in sync (M4)

```mermaid
sequenceDiagram
    participant Rep as Rep (Slack / CLI)
    participant API as DealPilot API
    participant DB as Postgres
    participant R as Outbox relay (worker)
    participant J as Job loop (worker)
    participant HS as HubSpot

    Rep->>API: approve a change
    API->>DB: one transaction: approval + deal field + audit + outbox event
    R->>DB: claim the deal's next event (SKIP LOCKED, lease, in seq order)
    R->>HS: read the property (guard)
    alt HubSpot still holds the old value
        R->>HS: write the new value
    else HubSpot holds the new value
        Note over R: a redelivery: nothing to write
    else anything else
        Note over R: changed in HubSpot meanwhile: conflict, not overwritten
    end
    R->>DB: delivered / conflict + one crm_sync_log row

    Note over HS: a person edits the deal in HubSpot
    HS->>API: POST /webhooks/hubspot (signature v3)
    API->>DB: store each event once + queue a job
    J->>HS: read the property: value, when it was set, by whom
    alt our own write, or an edit already applied
        Note over J: ignored
    else someone else's edit
        J->>DB: deal field + human_crm audit row + pending proposals → conflict
    end
```

- **At least once, never twice.**
  - Approved changes leave through an outbox written in the approval's own transaction.
  - A relay in the worker delivers them strictly in order per deal, and a crash at any
    point means the delivery repeats.
  - Every write is safe to repeat. Companies and deals are upserted by unique
    `dealpilot_*` ids, so a retry finds the record it created.
  - Property writes are guarded: HubSpot is read first, and a value someone changed since
    the approval is never overwritten.
- **Failures.**
  - 429: waits for `Retry-After`, and the whole process pauses.
  - 5xx and timeouts: exponential backoff with jitter.
  - Any other 4xx: dead immediately, with HubSpot's reason and correlation id.
  - A dead event holds back the later events of its deal until it is replayed or skipped.
  - Every attempt is one `crm_sync_log` row.
- **HubSpot edits become conflicts.**
  - Webhooks are verified and stored once per event.
  - The worker asks HubSpot what the field holds now, since when, and who set it. Our own
    writes and edits already applied are ignored; anything else is a person's edit.
  - That edit updates the deal and is written to the audit log at the time it happened in
    HubSpot. Pending proposals for that field become `conflict`, which is the check M3
    reads.
  - Nothing inbound writes to HubSpot, so there are no sync loops.

Checked live against a HubSpot test account on 15 December 2026: an approved budget was in
HubSpot in under 2 seconds, and an edit made there turned the pending proposal into a
conflict in under 5.

Design and trade-offs: [ADR-007](docs/DECISIONS.md). Operating it: [docs/RUNBOOK.md](docs/RUNBOOK.md).

**Field mapping** ([hubspot/mapping.py](src/dealpilot/hubspot/mapping.py)). Writes are
strings; `""` clears a property.

| DealPilot | HubSpot property | Type |
|---|---|---|
| deal id | `dealpilot_deal_id` (custom, unique: the upsert key) | text |
| name | `dealname` (standard; set when the deal is created) | text |
| amount | `amount` (standard; set by approving a proposal) | number, in euros |
| stage | `dealstage` in the default pipeline, by position: discovery→Appointment scheduled … negotiation→Contract sent, closed won/lost | stage id |
| frameworks | `dealpilot_frameworks`: iso27001, soc2, tisax, gdpr | multiple checkboxes, whole set: `gdpr;iso27001` |
| competitors | `dealpilot_competitors` | text, `Certivo; Vanta` |
| budget min/max | `dealpilot_budget_min_eur`, `dealpilot_budget_max_eur` | number |
| next step | `hs_next_step` (standard) | text |
| deadline, next step date | `dealpilot_compelling_event_date`, `dealpilot_next_step_date` | date, `2027-06-30` |
| compelling event, MEDDPICC (metrics, economic buyer, decision criteria/process, paper process, pain, champion) | `dealpilot_<field>` | text |
| account id + name, domain, country, employees | `dealpilot_account_id` (custom, unique) + standard company properties | |

**Commands**

```bash
uv run dealpilot hubspot setup               # create the properties (safe to rerun)
uv run dealpilot hubspot backfill            # queue every deal not yet in HubSpot
uv run dealpilot outbox list                 # pending, in flight, dead
uv run dealpilot outbox show 3f2a9c1e        # one event and every attempt
uv run dealpilot outbox dead                 # the dead-letter queue
uv run dealpilot outbox replay --all-dead    # after fixing the cause
uv run dealpilot hubspot simulate scenarios  # retries, re-batching, bad signatures
```

**HubSpot setup** (a free developer test account; nothing here is needed for the tests):

1. **Accounts.** Create a free HubSpot account; every account includes the developer tools.
   In it, under Development › Testing › Test Accounts, create a developer test account. It
   gets a 90-day Enterprise trial and expires after 90 days without API calls.
2. **CLI.** Install Node.js 22 or later, then the HubSpot CLI: `npm install -g @hubspot/cli`.
   Run `hs account auth` and paste the main account's key from Development › Keys › Personal
   Access Key. The app is uploaded to the main account and installed in the test account.
3. **Tunnel.** Start one: `cloudflared tunnel --url http://localhost:8000`. Put its `https://…`
   URL + `/webhooks/hubspot` into `targetUrl` in
   [hubspot/src/app/webhooks/webhooks-hsmeta.json](hubspot/src/app/webhooks/webhooks-hsmeta.json),
   then run `hs project upload` in `hubspot/`. A quick tunnel gets a new URL each start:
   update and upload again.
4. **Install.** In HubSpot, open the project's app › Distribution › Add test install, and
   install it into the test account.
5. **`.env`.** Set these values (see `.env.example`):
   - `HUBSPOT_ACCESS_TOKEN`: the app's Distribution tab › Show
   - `HUBSPOT_CLIENT_SECRETS`: the Auth tab
   - `HUBSPOT_WEBHOOK_URL`: the same URL as `targetUrl`
   - `HUBSPOT_PORTAL_ID`: the test account's id
6. **Run.** `uv run dealpilot hubspot setup`, start the API and the worker,
   `uv run dealpilot crm seed`, `uv run dealpilot hubspot backfill`.

Optional: rename the default pipeline's stage labels in HubSpot to Discovery … Negotiation.
The ids, which the mapping uses, don't change.

## How follow-ups and proposals are made (M5)

```mermaid
sequenceDiagram
    participant Rep as Rep (Slack / CLI)
    participant API as DealPilot (API / CLI)
    participant W as Worker
    participant LLM as Model
    participant HS as HubSpot

    Rep->>API: decide the last change from a call
    API->>W: job: draft the follow-up
    W->>LLM: approved facts a customer may see
    loop until the checks pass, at most 3 times
        LLM-->>W: subject + middle part
        W->>W: any number, date, price or framework not in the facts?
    end
    W->>Rep: draft (or a plain one written by code)
    Rep->>API: approve / edit / reject
    Note over Rep: exports it and sends it from their own mail app

    Rep->>API: draft a proposal
    API->>API: price list + deal = quote (no model) → PDF
    Rep->>API: approve
    API->>HS: the deal's amount, through the outbox
```

- **The model never sets a price, picks a recipient or sends anything.** It rephrases a few
  approved facts. It never sees the transcript, or our notes on budget, buyer and rivals.
- **Code checks every draft.** A number, date, weekday, price, framework or promise that
  isn't in the facts sends it back with the reason. If no draft passes, code writes a plain
  email.
- **Prices are calculated.** A versioned price list, whole cents, one rounding rule. More than
  10% extra discount needs an admin.
- **A proposal has no model text.** The same content gives the same file, byte for byte, and
  its hash is stored.
- **Approved is final.** A database trigger refuses any later change. Approving a proposal sets
  the deal's amount, which reaches HubSpot like every approved change.

Decisions and trade-offs: [ADR-008 and ADR-009](docs/DECISIONS.md).

```bash
uv run dealpilot proposal price --employees 140 -f iso27001 --audit    # just calculate
uv run dealpilot email list                                            # drafts to decide
uv run dealpilot email show 2eb03f30                                   # text + the facts used
uv run dealpilot email approve 2eb03f30 --as U0123ABCD
uv run dealpilot email export 2eb03f30                                 # .eml, opens as a draft
uv run dealpilot proposal draft "Brandt" --audit --as U0123ABCD        # price + PDF
uv run dealpilot proposal approve 42d72d8e --as U0123ABCD              # amount → HubSpot
uv run dealpilot proposal export 42d72d8e                              # the PDF
```

ComplyCo and its prices are fictional.

## How good is it? (M6)

16 synthetic calls have labels: the facts a careful reader would put into the CRM. `dealpilot
eval` asks a model about every call, keeps its raw answers, and compares them with the labels in
code. No second model judges.

| Local model (`qwen3:4b`), three rounds | |
|---|--:|
| Found: frameworks, budget, dates and names | 56% (50-63) |
| The same without the quote check | 79% (78-80) |
| Found: free text (pains, objections, next steps, MEDDPICC) | 48% (44-52) |
| Frameworks and competitors that fill an empty CRM field unseen: different from the labels | 2 of 52 |

The percentages are averages, with the lowest and highest round in brackets.

> **Read these numbers with care.** Claude wrote the labels, and no person has checked them yet.
> The calls are synthetic, and real ones are probably harder. As a model for DealPilot, Claude
> hasn't been measured yet.

- **The quote check drops more true facts than wrong ones** with this model, mostly because it
  quotes one word ("TISAX") where the prompt asks for the sentence.
- **Dates always wait for a person now.** Of the 81 dates this model would have written into an
  empty CRM field unseen, 44 differed from the labels: a wrong year, or the date of a later step.
  It was as sure of them as of the right ones, so no threshold could stop them.
- **Free text can still fill an empty field** when the model is confident, and the eval can't tell
  whether it's right. So with a local model, set `AUTO_APPLY_ENABLED=false`.

All numbers: [data/evals/README.md](data/evals/README.md). The rules behind them, and what
follows: [ADR-010](docs/DECISIONS.md).

```bash
uv run dealpilot eval run ollama         # 2 hours per round; run it again to continue
uv run dealpilot eval run anthropic      # about 5 cents per round, stops at --max-usd
uv run dealpilot eval report --save      # score the saved answers again, without a model
uv run dealpilot eval explain roth-zulieferer-call2   # every fact: found, missed, dropped
uv run python scripts/gold.py review     # check the labels yourself, call by call
```

**Is everything all right?** One command answers that from the database: dead or stuck work,
conflicts, what the model costs and how long it takes, how many facts the quote check dropped,
and how often people rejected a proposal. It exits with 1 if something is dead or stuck, so a
scheduled task can raise the alarm ([ADR-011](docs/DECISIONS.md), [runbook](docs/RUNBOOK.md)).

```bash
uv run dealpilot status
```

## How people use it (M7)

In Slack, as above, or in the browser. The deal page (the picture at the top) is the call itself,
marked up like a printed transcript.

- **Every change stands next to its words.** They are highlighted, and the change is a note in the
  margin. Yellow means that it waits for somebody. The deal's owner or an admin approves, edits or
  rejects it right there. Below the call they decide the follow-up email and draft proposals.
- **A long call stays short.** Where nothing is marked for a while, the page folds it away.
- **One path for every decision.** Slack, the terminal, the pages and the API call the same
  function: check the person, decide, queue what follows. So the Slack message, the audit log and
  HubSpot stay in step, wherever somebody clicks.
- **"Approve all" means all that you saw.** The form names the changes that were on the page. One
  that came in meanwhile stays open.
- **"Nothing to decide" means that the call was read.** While the model is still at it, or if it
  couldn't read the call, the page and the API say so.
- **A login without passwords.** An operator makes a personal token. The login page swaps it for a
  session of 12 hours, and logging out ends it. The database only holds hashes.
- **Made for hostile text.** Anybody can say or write anything in a call or an email. The pages
  have no JavaScript, so the browser is told to run none at all.
- **A small JSON API** for other programs, documented at `/docs`.

Decisions and trade-offs: [ADR-012](docs/DECISIONS.md).

```bash
uv run dealpilot token create jonas.weber@complyco.example    # shown once; log in with it at /login
uv run dealpilot token revoke jonas.weber@complyco.example    # ends all tokens and sessions

curl -H "Authorization: Bearer $TOKEN" localhost:8000/api/deals
curl -H "Authorization: Bearer $TOKEN" localhost:8000/api/deals/<deal-id>
curl -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
     -d '{"decision": "edit", "value": "30000"}' localhost:8000/api/changes/<change-id>/decision
curl -H "Authorization: Bearer $TOKEN" localhost:8000/api/status
```

## Synthetic data

```bash
uv run python scripts/generate_synthetic.py --dry-run     # specs + cost estimate, no API calls
uv run python scripts/generate_synthetic.py --max-usd 8   # 40 calls + 10 emails; resumable
uv run python scripts/gold.py new data/synthetic/transcripts/<file>.json
uv run python scripts/gold.py check                       # schema + every quote verbatim
```

The scenario specs (companies, people, triggers, objections, budgets, dates) are generated
in code from a fixed seed. Claude only writes the dialogue for each spec.

## A demo to click through

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/suyasshx/dealpilot)

DealPilot in one container, small enough for a free host. A visitor needs no account: they play
Jonas, a sales rep, read his calls, and approve or reject what waits for him.

- **Every guest gets a database of their own,** copied from the sample data in a moment. So
  nobody finds what the visitor before has already decided.
- **What is real:** the pages, the queue, the checks and the policy, and the answers of the model:
  a small local one gave them, and they were saved. **What isn't:** the people and calls are made
  up, and HubSpot is only simulated.
- **No secrets and no costs.** There is no key in it, and nothing leaves the container.

```bash
docker build -t dealpilot-demo . && docker run -p 8000:8000 dealpilot-demo
```

CI builds the image, starts it with 512 MB and a tenth of a CPU, and visits it like a guest
([demo/visit.py](demo/visit.py)). Decisions and trade-offs: [ADR-013](docs/DECISIONS.md).

## Quickstart (Docker)

```bash
cp .env.example .env                 # then set the secrets in it and ANTHROPIC_API_KEY
docker compose up -d --build         # postgres, migrations, api :8000, worker
uv sync                              # local tooling for the simulator
uv run dealpilot simulate scenarios  # 14 deliveries: valid, duplicate and bad
curl localhost:8000/health
uv run dealpilot crm seed            # the sample reps and deals
uv run dealpilot token create jonas.weber@complyco.example   # then open localhost:8000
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
  agents/     LLM clients, prompts, the ask-check-retry loop, extraction, evidence check
  changes/    proposed changes, risk policy, decide()
  review/     who may decide, and the one path every person's decision takes
  pricing/    versioned price lists and the price calculation
  documents/  follow-up emails and proposals: drafting, checks, PDF, decisions
  slack/      review messages and interactions
  outbox/     relay: ordered claims, retry rules, delivery loop, operator queries
  hubspot/    CRM client, field mapping, delivery, webhook signatures, inbound events
  evals/      ask a model about the labelled calls, score its answers, the results table
  ops/        the numbers behind `dealpilot status` and the status page
  web/        login and tokens, the pages (templates, stylesheet), the JSON API
  demo/       the demo: a door for guests, a database for each, stand-ins (ADR-013)
  api/        app factory, health
  cli/        `dealpilot` CLI (simulators, review, email, proposal, outbox, hubspot, eval, status,
              token)
hubspot/      HubSpot app config (uploaded with `hs project upload`)
slack/        Slack app manifest
migrations/   Alembic (0001: full schema + append-only triggers; 0002: reviews; 0003: relay;
              0004: documents; 0005: access tokens)
tests/        unit/ (no DB), integration/ (real Postgres)
data/synthetic/  fictional fixtures and the labels (gold/)
data/evals/   every model answer, and the results table made from them
```
