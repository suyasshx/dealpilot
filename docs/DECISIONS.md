# Architecture decisions

Short ADRs. Each one gives the context, the decision, and what we gave up.

---

## ADR-001: Job queue in Postgres, not Redis/Celery

**Context.** Every webhook needs processing outside the request. The work is tens of jobs
per minute, not thousands per second.

**Decision.** A `jobs` table, claimed with `UPDATE … WHERE id = (SELECT … FOR UPDATE SKIP LOCKED)`.
Each claim takes a lease (`lease_until`), so a crashed worker's job is re-claimed once the
lease expires. Failures retry with exponential backoff and full jitter. After `max_attempts`,
or on a `PermanentError`, the job goes to `dead`. Every attempt is recorded in `job_runs`.

**Why.**
- **Same transaction as the data.** The webhook writes `raw_event` and its job in one
  commit, so "event stored, job lost" can't happen. With Redis you would need an outbox
  just to enqueue reliably.
- **One service less** to run, back up and monitor. The queue can be inspected with plain SQL.
- **Atomic with the handler.** The handler's writes and `status='succeeded'` commit together.
  A failed handler rolls back its partial writes before the failure is recorded.

**Trade-offs.** Polling, with a 1 s default interval, adds latency. LISTEN/NOTIFY could remove
it if that ever matters. Throughput tops out far below Redis's, which is fine at this volume
and revisited under "10x volume". Finished jobs should be archived eventually. The claim
uses a partial index, so they don't slow claims down.

---

## ADR-002: Store raw webhooks immutably, deduplicate in two layers

**Context.** Webhook senders retry: on timeouts, on 5xx, and sometimes for no reason. We may
also need to re-process old events after a bug fix or a schema change.

**Decision.**
1. **Validate before storing.** Signature first, then payload schema. Unauthenticated or
   malformed requests are rejected (401/422) and never stored. The sender sees the error
   and can fix it.
2. **Store exactly what arrived.** `raw_events.body` holds the request bytes, and a database
   trigger blocks UPDATE and DELETE.
3. **Delivery dedupe.** Unique `(source, idempotency_key)`. A retry returns the original
   `event_id`. The same key with a different body is a `409`, not a silent overwrite.
4. **Business dedupe.** Unique `(kind, source_ref)` on `interactions` (the recorder's call
   ID or the email's Message-ID). It catches the same call delivered under two different
   keys.

**Trade-offs.** Raw bodies cost storage, which is small for text. A retention policy
belongs in the 10x plan. Making the tables append-only means corrections are new rows,
never edits. That is the point.

---

## ADR-003: Text + CHECK constraints instead of Postgres ENUM types

Adding a stage or status becomes a one-line constraint change in a migration, instead of
`ALTER TYPE … ADD VALUE`, which has transaction restrictions and can't remove values.
The database still rejects unknown values.

---

## ADR-004: Evidence-gated extraction with structured output

**Context.** LLM output will update a CRM that a sales team trusts. A confident
hallucination, such as an invented budget, an imagined competitor or a wrong deadline, is
worse than a gap.

**Decision.**
- **Every fact is quoted.** Each fact is `Cited[T]`: value, confidence, and a verbatim
  quote. The schema offers no way to state a fact without evidence. Absence is `null` or `[]`.
- **Check in code, not by a second model.** Code checks each quote against the stored
  transcript, which makes the check deterministic, free and explainable. Facts that fail
  are removed and logged in `dropped_fields`, so the eval can track the drop rate.
- **Structured output via `create()`.** The SDK's `parse()` raises on a Pydantic failure
  and the response's token usage is lost, even though the call was paid for. So we call
  `create()` with a JSON schema and validate the text ourselves, and every paid attempt
  lands in `llm_calls`.
- **No chunking.** The model's context is far larger than a sales call (about 15k tokens
  per hour). Chunking adds merge logic and splits evidence across chunks. Instead we count
  tokens and refuse outliers (`budget_exceeded`).
- **Budget by worst case.** Before each call we compare `spent + worst_case(next call)`
  with the run budget. That bound is conservative but can never overspend.
- **Retry with feedback.** Validation errors are appended to a fresh request; we don't
  continue a conversation. A refusal is not retried (the server-side fallback already
  tried another model). A truncated output is.
- **The extractor is pure.** It takes a transcript and returns an outcome, with no
  database access. The job adapter stores it. That keeps it easy to unit-test and lets the
  eval harness reuse it unchanged.

- **Haiku 5.5 by default.** Its list price is about 40× below Opus 5.5 ($0.10 / $0.50 vs
  $4 / $20 per million tokens, for prompts up to 100K tokens). The evidence gate limits the
  main risk of a smaller model, unsupported claims. What's left is recall, which the M6
  eval measures per model, so the choice can rest on numbers. The cost table models Haiku's
  second rate card for prompts over 100K tokens.

**Trade-offs.**
- **Strict matching drops some true facts.** When the model "cleans up" a quote, the fact
  is lost. The eval will show how often, and normalization can be loosened if needed.
- **Words, not speakers, are verified.** Attribution (who said it) is not checked.
- **The model call happens inside the job's DB transaction**, holding a connection for up
  to a minute. That's fine at this volume; at 10x, split the job into a call step and a
  store step.

---

## ADR-005: A local model (Ollama) for development, Claude for deployment

**Context.** Building and testing the pipeline means many LLM calls. They should cost
nothing during development, without forking the code between "dev" and "prod".

**Decision.** One small interface (`LlmClient`: count tokens, complete, worst-case cost,
input limit) with two adapters, picked by `LLM_PROVIDER`:
- `ollama`: a local open-weight model (default `qwen3:4b`, sized for a 4 GB GPU). Free.
- `anthropic`: the Claude API (default Haiku 5.5). Used for deployment.

Each adapter converts its provider's "retrying won't help" errors (bad request, bad
credentials, missing model) into one `LlmPermanentError`, so the job code has no
provider-specific branches.

**What the Ollama adapter adds for safety.**
- **Context window.** It reports its input limit (`num_ctx` minus room reserved for the
  answer), because Ollama silently drops the start of a prompt that is too long.
- **Token counting.** Ollama has no counting endpoint, so the adapter estimates
  conservatively (3 characters per token).
- **Schema in the prompt.** It shows the model the JSON schema as well as constraining the
  output to it, which helps small models a lot.

**Trade-offs.** A 4B local model is much weaker at this task than Claude. Expect more facts
dropped by the evidence check and lower recall; quality numbers come from the Claude run
in the M6 eval. Ollama has no request IDs, prompt caching or refusal fallback.

---

## ADR-006: The LLM proposes, people (or an explicit policy) approve

**Context.** A wrong CRM update costs trust fast, and an LLM is sometimes wrong. But asking a
rep to approve every trivial fact means they stop reading and click "approve all".

**Decision.**
- **The model never writes to the deal.** An extraction becomes *proposed changes*, one per
  field, each with old value, new value, evidence quote and confidence. Only `decide()`
  writes a deal field, and only for an approved change. It writes the approval, the field,
  the audit entry and the outbox event (for HubSpot, M4) in one transaction.
- **Risk decides who approves.**
  - *High risk, always a person:* overwriting an existing value, and the fields a forecast
    or relationship depends on (stage, budget, economic buyer, champion).
  - *Low risk:* filling an empty field, or adding to a set (a new framework or competitor).
  - *Auto-apply:* low risk with confidence ≥ 0.85, recorded as approved by
    `policy:auto_apply_v1`, so the audit trail looks the same as a human approval.
- **Conservative merges.**
  - Sets only grow: silence about a competitor is not evidence it left.
  - Stage only moves forward, and closed deals are never moved.
  - A newer conversation supersedes undecided proposals for the same field.
- **Stale guard.** Approving checks that the deal still holds the proposal's `old` value.
  If someone changed it in between, the change becomes `conflict`, not an overwrite. A
  human CRM edit made after the conversation (from the audit log, fed by HubSpot webhooks
  in M4) marks the proposal `conflict` up front.
- **Slack is just a client of `decide()`.**
  - Every request's signature is verified; only the deal owner or a configured admin can
    decide.
  - Decisions run inline, because Slack wants an answer within 3 s and they're pure
    database work. Re-rendering the message is a queued job.
  - The same `trigger_id` is processed once.
  - Payloads are stored with Slack's legacy `token` removed, because `raw_events` is
    append-only and a stored credential could never be deleted.

**Trade-offs.** Auto-apply is a policy choice. The threshold is a setting, and auto-apply can
be switched off entirely. The per-field risk list is in code (`changes/fields.py`), so
changing it is a code review, which is the point.

---

_Planned: ADR-007 outbox pattern for CRM writes (M4), ADR-008 deterministic pricing (M5)._
