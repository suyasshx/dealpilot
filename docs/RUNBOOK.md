# Runbook

Is everything running, and what to do if not. Most of it is about the sync with HubSpot;
design background: ADR-007, ADR-011 and ADR-012 in [DECISIONS.md](DECISIONS.md).

## Is everything all right?

```bash
uv run dealpilot status              # the last 7 days
uv run dealpilot status --days 1
```

The status page of the web app shows the same numbers, behind the login.

It starts with what needs a person, or with "Nothing is stuck." The exit code is 0 if all is
well, 1 if something needs a person, and 2 if the database can't be reached. So a scheduled
task can raise an alarm:

```bash
uv run dealpilot status || echo "DealPilot needs attention"
```

| It says | What it means | What to do |
|---|---|---|
| job(s) open for more than 15 minutes | the worker is down or overloaded, or the job waits for something: its last error is in the list | start the worker; for a HubSpot error see below |
| dead job(s) | a job gave up after its last attempt, or at once because trying again can't help | fix what the error names, then run the job again or close it (below) |
| change(s) for HubSpot are dead and hold back more | HubSpot refused an approved change; the later ones of that deal wait | "Dead letters growing" below |
| change(s) for HubSpot open for more than 15 minutes | the relay isn't running: no worker, or no `HUBSPOT_ACCESS_TOKEN` | set the token, restart the worker |

**Run a dead job again**, with its id from the list. Nothing is applied twice: what a job writes
is only saved together with its success. At worst, a Slack message is posted a second time.

```sql
update jobs set status = 'queued', attempts = 0, run_after = now(), finished_at = null
where id::text like '3f2a9c1e%' and status = 'dead';
```

**Or close it** if it isn't worth running again. Until then it counts as needing attention,
however old it is. Its failed attempts and their errors stay in `job_runs`.

```sql
update jobs set status = 'succeeded' where id::text like '3f2a9c1e%' and status = 'dead';
```

The rest of the screen is for a regular look:
- **Model calls:** cost, and how long they take. "Cut off" are answers that hit the token limit
  or were refused. If it goes up, look at the length of the calls.
- **Extractions:** how many facts the quote check dropped, and why. What is normal per model is in
  [data/evals/README.md](../data/evals/README.md), "share of all facts". A jump after a new model
  or prompt means it quotes badly.
- **Proposals:** what was filled in without asking, and what people approved, edited or rejected.
  A field that is rejected often is one the model gets wrong. A proposal counts on the day it was
  made, and a conflict on the day of the approval, whatever happened later.

## Where to look

| Question | Command or query |
|---|---|
| What is still owed to HubSpot? | `uv run dealpilot outbox list` (pending, in flight, dead) |
| What is stuck? | `uv run dealpilot outbox dead`: dead events, each with the reason and how many events of its deal wait behind it |
| What happened to one change? | `uv run dealpilot outbox show <id>`: payload, every attempt, every HTTP call, HubSpot's correlation id |
| Recent outbound failures | `select occurred_at, outcome, http_status, hubspot_correlation_id, detail->>'error' from crm_sync_log where direction = 'out' and outcome <> 'ok' order by id desc limit 20;` |
| What did webhooks do? | `select occurred_at, outcome, property, detail->>'reason' from crm_sync_log where direction = 'in' order by id desc limit 20;` |
| Inbound jobs that failed | `select id, status, attempts, last_error from jobs where kind = 'process_hubspot_event' and status <> 'succeeded';` |
| Why couldn't a call be read? | `select version, status, error from extractions where interaction_id = '<id>' order by version;` with the id from the deal page. No row: its job died, and `uv run dealpilot status` shows the error. Afterwards: `uv run dealpilot extract requeue <id>` |
| One request end to end | every JSON log line carries `correlation_id`; outbox events and jobs store it too |

The worker logs `outbox event dead` (error level) for every dead event, `HubSpot rate
limit` for every 429, and `outbox relay off` at startup when `HUBSPOT_ACCESS_TOKEN` is
missing.

## Who gets in, and what they may do

```bash
uv run dealpilot token create jonas.weber@complyco.example --days 90   # shown once
uv run dealpilot token revoke jonas.weber@complyco.example             # ends everything, at once
```

The person must be a user already (`uv run dealpilot crm seed`). The token opens the login page and
the API. **Somebody leaves, or a token was seen by others:** revoke, and make a new one if needed.
Who logged in, and who made or revoked a token, is in the audit log:

```sql
select occurred_at, action, actor_type, actor_id from audit_log
where action in ('web.login', 'token.created', 'token.revoked') order by id desc limit 20;
```

- **"This token doesn't work":** it is mistyped, expired, or revoked. We can't look it up, only its
  hash is stored: make a new one.
- **The login page comes back after logging in:** the site is opened over plain http, and outside
  localhost the cookie is only sent over https. Use https, or a tunnel.
- **"This form didn't come from DealPilot":** a proxy changes the `Host` header. It has to pass on
  the one the browser sent.
- **Somebody can read but not decide:** only the deal's owner (`deals.owner_id`) and admins may.
  Admins are the users whose Slack id is in `SLACK_ADMIN_USER_IDS`, on the web as well as in Slack.
  Link the id with `uv run dealpilot crm link-slack EMAIL SLACK_ID`.

## HubSpot is down (5xx, timeouts)

**You see:** `crm_sync_log` rows with outcome `retry` and http_status 5xx or none (a
timeout); outbox events pending with `failures` going up.

**What happens by itself:** each delivery backs off exponentially with jitter (2 s, 4 s, 8 s
… capped at 10 minutes), so a recovering HubSpot isn't hit by everything at once. Only the
oldest event of each deal is tried; the rest of that deal waits behind it. After 12 failed
attempts (about 20 minutes on average, under 40 at most) an event goes dead. Inbound webhook
jobs try again every 30 seconds for as long as it takes, and HubSpot itself keeps retrying
webhooks we failed to take for 24 hours.

**What to do:** check status.hubspot.com. Nothing else while it's down. Once it's back:
`uv run dealpilot outbox dead`, then `uv run dealpilot outbox replay --all-dead`.

## 429 storm (rate limited)

**You see:** `HubSpot rate limit` in the logs, `crm_sync_log` rows with http_status 429 and
outcome `retry`, events pending with `failures` unchanged (a 429 is not counted as a
failure, so nothing goes dead from it).

**What happens by itself:** the event is rescheduled for HubSpot's `Retry-After` (or the
10-second window, or an hour for the daily limit), and the HubSpot client refuses every
other call in the process until then: the relay stops claiming and inbound jobs wait
without using up attempts.

**What to do:**
- Burst limit (`policyName` TEN_SECONDLY_ROLLING, 100 requests per 10 s per app on a free
  portal): lower `OUTBOX_RELAY_CONCURRENCY` and restart the worker. Each delivery makes 3
  calls (read the value, ask who set it, write); each inbound event makes 1.
- Daily limit (`DAILY`, 250,000 per day per portal on free, shared by all apps): find the
  other integration using the portal's budget. It resets at midnight in the portal's time
  zone; DealPilot retries every 15 minutes meanwhile.

## Dead letters growing

**You see:** `uv run dealpilot outbox dead` lists events; the worker logged `outbox event
dead`.

A dead event holds back the later events of its deal, so act on the oldest first. Read the
reason (`last_error`, or `outbox show <id>` for the full attempt):

| Reason | Cause | Fix |
|---|---|---|
| 400 `VALIDATION_ERROR`, unknown option or property | a property or option is missing in the portal | `uv run dealpilot hubspot setup`, then replay |
| 400 `VALIDATION_ERROR` from a validation rule | an admin rule in HubSpot rejects the value (enforced on API writes since 2026-09) | change the rule, or skip the event and fix the value in HubSpot by hand |
| 401 `INVALID_AUTHENTICATION` | token revoked or rotated | see "Token revoked" |
| 403 `MISSING_SCOPES` | the app lacks a scope | add it to `hubspot/src/app/app-hsmeta.json`, `hs project upload`, reinstall, then replay |
| "no longer exists (deleted or merged)" | someone deleted or merged the deal in HubSpot | DealPilot never recreates it: skip its events (`outbox skip <id> --reason "deleted in HubSpot"`) |
| "gave up after 12 failed attempts" | a long outage | replay once HubSpot answers again |

Then `uv run dealpilot outbox replay --all-dead` (or one id at a time).

## Token revoked, or the client secret rotated

**Access token** (every delivery fails with 401 and goes dead, one per deal; the rest of each
deal waits):
1. In HubSpot: Development › Projects › your project › the app › Distribution: show (or
   rotate) the access token.
2. Put it in `.env` as `HUBSPOT_ACCESS_TOKEN` and restart the worker (and the API).
3. `uv run dealpilot outbox replay --all-dead`.

Edits people made in HubSpot meanwhile aren't lost: their jobs wait and are tried again
every 5 minutes, so they come through on their own.

**Client secret** (webhooks fail with 401; the API logs `hubspot webhook rejected: signature
mismatch`): HubSpot retries for 24 hours, so nothing is lost if you act within a day.
1. Put the new secret *first* in `HUBSPOT_CLIENT_SECRETS`, keeping the old one after a
   comma, and restart the API. Both are accepted now.
2. Rotate the secret in HubSpot (the app's Auth tab).
3. Once requests verify, remove the old secret and restart.

## Webhooks not arriving, or all rejected

- **Nothing arrives:** the tunnel URL changed (a quick `cloudflared` tunnel gets a new one
  each start). Update `targetUrl` in `hubspot/src/app/webhooks/webhooks-hsmeta.json`, run
  `hs project upload` in `hubspot/`, and set the same URL in `HUBSPOT_WEBHOOK_URL`.
  `hs app logs --type webhooks` shows HubSpot's side.
- **401 with "signature mismatch":** `HUBSPOT_WEBHOOK_URL` must be exactly the URL HubSpot
  calls (scheme, host, path), and `HUBSPOT_CLIENT_SECRETS` must hold the app's client
  secret.
- **401 with "timestamp outside tolerance":** the machine's clock is off by more than 5
  minutes.
- **Stored but `ignored`:** `crm_sync_log.detail->>'reason'` says why: a deal DealPilot didn't
  create (normal in the seconds after it creates one), a property it doesn't map, another
  portal (`HUBSPOT_PORTAL_ID`), or an edit that is already applied (a late or repeated event).

- **An edit never arrived** (the endpoint was unreachable for more than a day):
  `uv run dealpilot hubspot simulate send "Brandt" budget_max_eur` announces that field once
  more, and the worker picks up what HubSpot holds now.

To check the endpoint without HubSpot: `uv run dealpilot hubspot simulate scenarios`.

## Follow-up emails and proposals

- **No follow-up appeared after a call:** it's drafted only once every change from that call is
  decided (`uv run dealpilot review list`). Emails don't get one, and neither does a call
  without a customer on it, or one that a newer call has followed. The worker logs `no
  follow-up drafted` if the deal has no owner.
- **"Written without a model":** no draft passed the checks, or the model failed. The audit log
  (`document.drafted`, `context->>'model_problem'`) says why. The text is still correct.
- **A proposal can't be drafted:** the message says what is missing, usually the company size
  (`accounts.employee_count`) or a framework on the deal.
- **An email became `superseded`:** the customer has called again since. The newer call gets
  its own email once its changes are decided.
- **You extract a call again:** an email already drafted stays as it was. Reject it before you
  decide the new changes, and a new one is drafted from them.
- **Approving does nothing:** more than 10% extra discount needs an admin
  (`SLACK_ADMIN_USER_IDS`). If the deal changed, the offer expired, or someone changed the
  amount in HubSpot, the proposal becomes `superseded`: draft a new one.
- **The amount shows in dollars in HubSpot:** the portal's company currency isn't EUR.
  `uv run dealpilot hubspot setup` says so. DealPilot writes the number; HubSpot adds the
  currency.
- **New prices:** add `src/dealpilot/pricing/books/<version>.toml`, set `CURRENT` in
  `price_list.py`, and never edit an old list. Open proposals keep their prices until they are
  drafted again.

## Conflicts

A conflict means DealPilot did not overwrite something a person did. Two kinds:

- **A proposal became `conflict`:** someone edited that field in HubSpot after the
  conversation, so the proposal is older news. `uv run dealpilot review list --all`
  shows it. Nothing to fix; if the proposal is still right, edit the field in HubSpot.
- **An outbox event became `conflict`:** an approved change was not written because someone
  changed the field in HubSpot after the call it came from (an amount: after its approval), even
  if what they left is the value the approval was based on.
  `uv run dealpilot outbox list --status conflict`, `outbox show <id>` for the values. The
  webhook for that edit brings DealPilot in line with HubSpot; if it doesn't arrive, the field
  differs until someone edits it in HubSpot.

Conflicts don't hold back other events and are never retried.

## How to replay safely

`dealpilot outbox replay` turns dead events back into pending ones with a fresh failure
budget. It is safe to run at any time, as often as you like:
- **Order is kept.** A dead event is always the oldest unfinished event of its deal (the
  ones behind it waited), so the deal's events go out in their original order.
- **Nothing is applied twice.** Creating is an upsert by DealPilot's id, and a property
  write first checks what HubSpot holds: if the change is already there, nothing is sent.
- **Nothing newer is overwritten.** If the field changed in HubSpot since the approval, the
  replay ends as `conflict`, not as a write.

Replay only after fixing the cause; otherwise the events go dead again (and cost requests).
To give up on an event instead: `uv run dealpilot outbox skip <id> --reason "..."`; the
reason goes in the audit log, and the deal's later events go ahead. The change itself stays
approved: if the deal isn't in HubSpot yet, it is created with the skipped value.
