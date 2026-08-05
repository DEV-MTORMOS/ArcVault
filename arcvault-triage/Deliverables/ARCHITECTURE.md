# Architecture

## System design

The pipeline is six small modules wired in one direction: a file arrives, gets
analysed, gets decided about, and gets written out. Nothing downstream calls
back upstream.

```
data/inbox/*.json
      |  watchdog observer (on_created / on_moved) -> drain_inbox()
      v
runner.py        claims the file (rename into processing/), checks the
                  content-hash index, calls the pipeline, files the result
      |
      v
pipeline.py       parses the message, calls llm.py, calls rules.py,
                  assembles a TriageRecord
      |
      +--> llm.py       one Groq call: classify + enrich + summarise
      |                  (see PROMPTS.md)
      |
      +--> rules.py     pure functions: priority, routing, escalation
      |                  no I/O, no state, fully unit-testable
      v
write_records()   append to records.jsonl (source of truth),
                  rebuild records.json, append to escalation.jsonl
      |
      v
webhooks.py       POST the record to its queue's receiver, and
                  additionally to the escalation receiver if escalated
```

**What triggers what.** A `watchdog` observer watches `data/inbox/`. Any
create or move event calls `drain_inbox()`, which processes *everything*
currently in the inbox, not just the file that fired the event — events can
coalesce or arrive out of order, and a full drain is cheap and idempotent, so
"something changed" is all the signal the watcher needs to act on.

**Where state is held.** There are exactly two places:

1. **The filesystem position of the source file.** `inbox/ -> processing/ ->
   backup/` (or `failed/`) *is* the state machine — there is no separate
   status field to fall out of sync with reality. The move into `processing/`
   is a rename, which is atomic, so two runners racing for the same file
   cannot both claim it, and a crash mid-file leaves the file sitting in
   `processing/` as visible evidence rather than a silently lost message.
   `recover_stale()` returns anything found there back to the inbox on the
   next startup.
2. **`.processed_index.json`**, keyed by a SHA-256 of the file's *bytes*, not
   its name. Re-dropping an identical file is a no-op; editing it and
   dropping it again is new work. This is what makes the watcher safe to
   re-drain on every event instead of trying to track exactly which file
   changed.

`records.jsonl` is the append-only source of truth for output; `records.json`
is a pretty array rebuilt from it on every write, so the two can't drift.
Delivery to webhooks is logged separately and is explicitly best-effort — the
JSONL sinks exist before any network call, so a dead receiver costs a log
line, never a record.

**The split that matters:** `llm.py` decides nothing — it returns a validated
`LLMAnalysis` or raises. `rules.py` decides everything — priority, routing,
escalation — as pure functions of that analysis plus the message body. That
boundary is why `rules.py` has unit tests that never touch the network: every
routing and escalation outcome for this assessment's five sample inputs is
reproducible without an API key.

## Routing logic

Four of the five categories map straight to one queue: `Incident/Outage` and
`Bug Report` → Engineering, `Feature Request` → Product, `Billing Issue` →
Billing. `Technical Question` is the one category that legitimately spans two
teams — a question about SSO/SAML/audit logging belongs with IT/Security, a
generic "how does X work" belongs with Support — so it's the only category
that gets a second signal: a keyword net (`SECURITY_TOPIC_TERMS`) checked
against the message body plus the model's own extracted entities and
evidence. Checking the model's extractions and not just the raw body lets the
net catch a signal the customer phrased obliquely but the model restated
plainly.

Every routing decision keeps *both* the `intended_queue` (what the category
mapping says) and the `final_queue` (what actually happens after escalation
is applied) on the record. A message that would have gone to Billing but
escalated still shows the reviewer where it was headed — that's the
difference between "this needs a human" and "this needed a human, and here's
who owns the follow-up."

A classification below the confidence threshold overrides the category
mapping with `R-FALLBACK`, but the queue the category mapping *would* have
chosen is preserved as `intended_queue` rather than discarded — a reviewer
triaging the escalation queue shouldn't have to re-derive where a message was
probably going.

## Escalation logic

Escalation is the union of six independent checks, not a single gate, because
a reviewer benefits from seeing *all* the reasons a message needs attention,
not just the first one that matched:

| Code | Trigger | Why this one |
|---|---|---|
| E1 | Confidence < 0.70 | The threshold from the assessment brief. 0.70 is a starting point, not a derived number — see "Production scale" below for how it should actually get set. |
| E2 | Blast radius is `multiple_users` or `all_users` | The model's own structured read of scope, trusted directly. |
| E3 | Outage language present in the text | A keyword net as a second line of defense for when the model under-reads a signal like "stopped loading for everyone" without setting blast radius wide. |
| E4 | Billing discrepancy > $500 | Computed in `rules.py` from raw `charged_amount`/`expected_amount` the model extracted — never from a number the model itself computed. Keeping arithmetic and thresholds out of the prompt means the $500 figure can move without touching or re-testing the prompt. |
| E5 | Active security-incident language (breach, unauthorized access, credentials exposed) | Deliberately distinct from `SECURITY_TOPIC_TERMS` (routing): asking about SSO is a Technical Question; reporting a breach is an emergency regardless of category. |
| E6 | The LLM step failed outright after retries | A message is never silently dropped. Pipeline failure is itself an escalation reason, with the original text preserved. |

E2/E3 and E4's underlying discrepancy calculation deliberately duplicate
information already present in the priority-floor logic (`derive_priority`)
— priority and escalation are asked different questions ("how urgent" vs.
"does a human need to look at this before it moves") and can legitimately
disagree, so they're evaluated independently rather than one being derived
from the other.

The keyword nets (`OUTAGE_PHRASES`, `SECURITY_INCIDENT_PHRASES`,
`CORE_FUNCTION_LOSS_PHRASES`) are intentionally blunt. They exist as a
backstop for the case where the model's structured fields under-read a
signal that's present in the raw text, not as the primary signal. Growing
them indefinitely is how a rules layer rots — see "Production scale."

## What I'd do differently at production scale

**Reliability.** The filesystem-as-queue design is honest about being a
single-process, single-machine mechanism — fine for a demo, not for 160+
portfolio companies. At scale this becomes a real queue (SQS/Pub/Sub) with a
consumer group, and the content-hash dedupe logic in `runner.py` moves from a
local JSON file to whatever the queue's own delivery guarantees provide.

**Cost.** Every message costs one full LLM call today. At volume: cache
near-duplicate messages, route the high-confidence common cases (e.g.
unambiguous SSO questions) through a cheaper/smaller model and reserve the
larger model for genuinely ambiguous input, and batch where latency budgets
allow it.

**Latency.** The runner processes the inbox strictly sequentially. Concurrent
processing of independent files (bounded by a worker pool, respecting Groq
rate limits) would cut wall-clock time on a backlog without changing any
decision logic, since `rules.py` has no shared state to race on.

**Threshold and keyword-net tuning.** 0.70 confidence and $500 billing are
both judgment calls made without labeled data. The right next step is a small
labeled set, reviewer agreement measured against it, and the threshold
adjusted from that — not from intuition. Similarly, `SECURITY_TOPIC_TERMS`
and the outage/security keyword nets should eventually be replaced by an
evaluated classifier; a keyword list that keeps growing to catch new phrasing
is a maintenance trap the module's own docstring calls out.

**Observability.** Right now the only signal is per-message logs and
`webhook_deliveries.jsonl`. At scale, the metric that matters most is the
*rate* of E1 (low confidence) over time — a rising rate is the earliest
signal of model or input drift, and nothing here currently surfaces it as a
trend.

**Secrets.** Webhook URLs are treated as bearer credentials (the log redacts
them), which is correct as far as it goes, but they still live in `.env` in
plaintext. Production would put them in a secrets manager and add HMAC
signing on the outbound payload so a receiver can verify the sender.

## Phase 2, with another week

- Finish `record-fixtures` and `--offline`: capture real Groq responses into
  `fixtures/llm/` so the test suite and CI can run the full pipeline without
  an API key or non-determinism. The seam is already in `llm.py` and
  `config.py`; only the recording command is missing.
- A small labeled eval set (expected category/priority/queue per message),
  run automatically whenever `prompts.py` changes, so a prompt edit that
  regresses classification is caught before it ships rather than discovered
  in production.
- Tune the confidence and billing thresholds against real reviewer agreement
  instead of the assessment's stated defaults.
- A minimal reviewer view over `escalation.jsonl` (even a static HTML table)
  instead of asking a human to read raw JSON lines.
- Replace the webhook stub with a real ticketing system integration
  (Zendesk/Jira/Linear) so "routing" produces an actual ticket, not a POST to
  a URL that has to be interpreted by something else.
