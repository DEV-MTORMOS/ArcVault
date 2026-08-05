# ArcVault triage

AI intake and triage for unstructured customer messages. Drop a JSON message
into `data/inbox/`, and the pipeline classifies it, extracts the evidence behind
that classification, applies the routing and escalation rules, writes a record,
and hands it to the queue that owns the work.

## Setup

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"
Copy-Item .env.example .env      # then fill in GROQ_API_KEY and the webhook URLs
```

`pip install -e .` puts an `arcvault` command on the path. Without it, use
`python -m arcvault` with `PYTHONPATH=src`.

## Running

```powershell
arcvault run --once      # process everything in data/inbox, then exit
arcvault run --watch     # process the inbox, then keep watching it
```

Useful flags: `--force` reprocesses files the index has already seen,
`--data-dir` points at a different data directory, and `--offline` replays
recorded fixtures instead of calling Groq (no fixtures are recorded yet — see
*Not built yet*).

The exit code is non-zero if any file landed in `data/failed/`.

### Message format

One object, or an array of them. Only `body` is required; a missing `id` gets a
generated one and a missing `received_at` falls back to the file's mtime, each
noted in the record's warnings.

```json
{
  "id": "msg-001",
  "source": "Email",
  "received_at": "2026-02-10T09:14:00Z",
  "body": "I keep getting a 403 on the login page since your update."
}
```

There are five worked examples in `samples/`.

## Where things go

A source file takes exactly one path through the directories, and the move is
the state — nothing is tracked in memory:

```
data/inbox/  ->  data/processing/  ->  data/backup/     processed
                                   ->  data/failed/     plus a .error.txt saying why
```

Output lands in `data/output/`:

| file | contents |
| --- | --- |
| `records.jsonl` | every record, one per line. The source of truth. |
| `records.json` | the same records as a pretty array, rebuilt from the JSONL. |
| `escalation.jsonl` | the subset that escalated. |
| `webhook_deliveries.jsonl` | one line per delivery attempt, with the endpoint redacted. |
| `.processed_index.json` | content hashes of processed files, so a re-drop is a no-op. |

Re-dropping an identical file is skipped; editing it and dropping it again is
treated as new work. `--force` overrides that.

## Webhooks

Each queue has a receiver in `.env`. A record is POSTed to the receiver for its
intended queue, and an escalated record additionally goes to
`WEBHOOK_ESCALATION` — the same split as `records.jsonl` / `escalation.jsonl`.

| queue | variable |
| --- | --- |
| Engineering | `WEBHOOK_ENGINEERING` |
| Product | `WEBHOOK_PRODUCT` |
| Billing | `WEBHOOK_BILLING` |
| IT/Security | `WEBHOOK_IT_SECURITY` |
| Support | `WEBHOOK_SUPPORT` |
| *(escalations)* | `WEBHOOK_ESCALATION` |

Delivery is best effort: the JSONL files are written first, so a receiver that
is down or unconfigured costs a line in `webhook_deliveries.jsonl` and nothing
else. Failed POSTs retry three times on 5xx, 429, and transport errors, and
never on any other 4xx. Treat each URL as a credential — the path is the only
thing authenticating it, which is why the log redacts it.

## Layout

| module | responsibility |
| --- | --- |
| `config.py` | environment, thresholds, and every path the pipeline touches |
| `prompts.py` | the composite system prompt, in named sections |
| `llm.py` | the Groq boundary: one call per message, retry and repair |
| `models.py` | the three data contracts, as pydantic schemas |
| `rules.py` | every routing, priority, and escalation decision. Pure. |
| `pipeline.py` | sequences one file: parse, analyse, decide, emit |
| `webhooks.py` | the delivery sink |
| `runner.py` | the inbox state machine and the watcher |
| `cli.py` | argument parsing and presentation |

The split that matters is `llm.py` vs `rules.py`: the model classifies and
extracts, and deterministic code decides. Every routing and escalation outcome
is a pure function of the analysis and the message body, so it is testable
without an API key.

```powershell
.venv\Scripts\python.exe -m pytest -q
```

See [ARCHITECTURE.md](ARCHITECTURE.md) for system design, routing/escalation
rationale, and production-scale tradeoffs. See [PROMPTS.md](PROMPTS.md) for
the prompt, section by section, with the reasoning behind each part.

## Not built yet

- `record-fixtures`, which would capture Groq responses into `fixtures/llm/` and
  make `--offline` usable. Until then every run calls the API.
- `DECISIONS.md` — the source comments reference it for a couple of specific
  threshold calls (billing discrepancy vs. invoice total, the single-user
  priority floor); those are folded into `ARCHITECTURE.md` for now rather than
  kept as a separate log.
