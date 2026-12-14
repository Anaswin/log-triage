# logtriage

An observability service that turns a firehose of application logs into a short list of what
actually changed: which error shapes are brand new, and which ones just got loud.

![logtriage dashboard](https://github.com/user-attachments/assets/c6e3b6e4-f847-4bb1-a528-50ac8aefbc2d)

The dashboard at 1440px: totals, the error rate with the detection window shaded, the alert
feed, and every template with search, service, level and sort filters on top.

Seeded demo data, 60 minute window. One template spiking (z=82.6 against its own baseline) and one
brand new error shape.

## What it does

- **Ingests** log lines from a directory of files (`tail -f` style, survives rotation), or accepts
  them on `POST /api/ingest`. Three formats work out of the box: JSON lines, ISO-timestamped plain
  text, and Python's default logging format. Anything else falls back to a keyword guess at the
  level instead of being dropped.
- **Clusters** every message into a template by replacing the parts that vary per request: ids,
  UUIDs, hex, IP addresses, file paths, durations and numbers. The 3,165 seeded lines collapse into
  9 templates.
- **Counts** templates in fixed windows and compares the newest window against that template's own
  history with a z score, per template rather than per service.
- **Alerts** on the two things that matter during an incident: a rate spike, and an error shape that
  has never been seen before. Alerts post to a Slack webhook, or land in `data/slack_outbox.jsonl`
  when no webhook is configured.
- **Shows** the error rate per minute, the alert feed, and every template ranked by volume, with
  search and filters on top (text, service, level, sort) so you can go from "something is wrong" to
  the twelve lines that caused it. Clicking a template opens its raw lines with a copy button and a
  per-minute sparkline. The layout collapses to cards under 720px, and every panel has a real empty
  and loading state instead of a blank rectangle.

![template detail](https://github.com/user-attachments/assets/04ccaaf3-d2ea-4dae-a65e-d23283dabc3f)

The drawer behind any template: numbered raw lines, a per-minute sparkline for the last hour,
and copy buttons for the template or the lines themselves.

## Quick start

```bash
git clone https://github.com/Anaswin/log-triage.git
cd log-triage
bash run.sh
```

`run.sh` (run it with `bash run.sh` if the clone did not keep its executable bit) creates a virtualenv, installs dependencies, generates 90 minutes of sample logs, loads
them, and serves the dashboard on <http://127.0.0.1:8000>. The seed only runs when
`data/logtriage.db` is missing, so restarting does not duplicate anything.

Point it at real logs:

```bash
WATCH_DIR=/var/log/myapp ./run.sh
```

Send alerts to Slack:

```bash
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/... ./run.sh
```

Use Postgres instead of SQLite:

```bash
pip install "psycopg[binary]"
DATABASE_URL=postgresql+psycopg://user:pass@localhost/logtriage ./run.sh
```

## Demo the detection

Two buttons in the header:

- **Inject demo burst** appends 140 `UpstreamTimeoutError` lines through the normal ingestion path
  and runs detection immediately, so a template that has never been seen alerts as new in about a
  second.
- **Run detection** runs the scan on demand instead of waiting for the 30 second loop.

`POST /api/demo/burst` does the same thing from the command line.

## How it works

```
log files ──┐
            ├──> parse ──> normalise ──> template hash ──> events + templates (SQLite / Postgres)
POST /api/ingest ─┘                                              │
                                                                 v
                                        detector (every 30s) ──> alerts ──> Slack webhook
                                                                 │        └> data/slack_outbox.jsonl
                                                                 v
                                                        FastAPI JSON API ──> React dashboard
```

### Normalisation: what counts as "the same error"

Ordered regex rules, specific shapes before generic ones:

| raw | template |
| --- | --- |
| `connection pool exhausted (40/40 in use, waiting 12s) at db/session.py:88` | `connection pool exhausted (<n>/<n> in use, waiting <num><unit>) at <path>:<n>` |
| `connection pool exhausted (39/40 in use, waiting 3s) at db/session.py:91` | *(same template - one cluster, not two)* |
| `delivered event evt_0f17a300 to merchant m12 in 240ms` | `delivered event evt_<hex> to merchant m<n> in <num><unit>` |

The fingerprint is `sha1(level | service | template)`, so the same wording at WARN and at ERROR
stays separate: the level is part of the identity.

### Detection: the math and why it looks like that

Every 30 seconds the detector counts error-level events per template in two ranges:

- **current window**: the last 5 minutes
- **baseline**: the 12 five-minute windows before it (one hour of history)

For each template that has at least 5 events in the current window:

```
z = (count - mean) / max(std, 1.0)
```

An alert is raised when `z >= 3`. If the template has no history at all, it is raised as
`new_template` instead, because "never seen before" is the first thing you want to know in an
incident.

The choices behind that:

- **Per template, not per service.** A service going quiet must not hide an error that got ten
  times louder, and a busy service must not alert on everything because it is busy.
- **5 minute windows, 12 of them.** Long enough that one retry storm does not move the mean, short
  enough that "normal" follows today's traffic instead of a week-old average.
- **`max(std, 1.0)`.** A template that has been perfectly steady has std 0, which would divide by
  zero and alert on its first extra event. The floor of 1.0 event is the smallest change that can
  mean anything.
- **`min_count = 5`.** One event is never a spike, whatever the maths says.
- **Deduplication** on `(template, window, kind)`, so a 30 second scan loop cannot spam the same
  alert six times per window.

## API

| endpoint | what it returns |
| --- | --- |
| `GET /api/overview?minutes=60` | totals, per-minute error series, top templates, latest alerts, detection config |
| `GET /api/templates?q=&level=&service=&sort=&limit=` | filtered template list plus matching and total counts |
| `GET /api/templates/{hash}` | one template plus its most recent raw lines |
| `GET /api/alerts?limit=` | alert feed |
| `POST /api/scan` | run detection now, return the alerts it raised |
| `POST /api/ingest` | `{"lines": [...]}` or `{"text": "..."}`, max 5000 lines |
| `POST /api/demo/burst` | inject a synthetic incident, then scan |
| `GET /api/health` | liveness plus which database is in use |

## Project layout

```
logtriage.py       the whole backend: config, storage, parsing, normalisation,
                   ingestion, detection, alerting, API (one module, ~900 lines)
seed.py            generates 90 minutes of realistic sample logs and loads them
test_logtriage.py  23 unit tests: parser, normaliser, detector, filters
index.html         dashboard shell
app.js             the whole UI (React 18 + htm, no build step)
styles.css         dark theme
vendor.js          React, ReactDOM and htm, concatenated (all MIT)
run.sh             one command: venv, deps, seed, serve
```

## Tests

```bash
python -m unittest -v
```

The three that matter: the same error from two different requests produces one fingerprint;
two different errors stay apart; a steady error does not alert while a burst does, and the same
window cannot alert twice. There is also a regression test for the window boundary: a burst that
ended a minute ago must still be found, which is why the detection window rolls instead of snapping
to fixed five minute buckets.

The dashboard's filters are tested against a real database rather than through HTTP, in
`query_templates`, so search, service, level, sort, the limit and the matching/total counts are all
covered.

## Design decisions worth defending

- **One module.** The whole pipeline is ~900 lines. Splitting it into eight files would be ceremony;
  the section comments are the map. It becomes a package the day a second process needs to import
  the detector.
- **Naive UTC everywhere.** SQLite cannot store timezones, so pretending they exist would only move
  the bug. Timestamps are parsed to UTC, stored without tzinfo, and rendered with a trailing `Z`.
- **SQLite by default, Postgres by env var.** The demo has to run with one command on a fresh
  machine, and SQLAlchemy makes the switch a connection string. WAL mode is on so the tailer can
  write while requests read.
- **Templates stored, not recomputed.** Normalisation is the expensive, changeable part. Storing the
  result means a query for "everything from this cluster" is one indexed lookup, and the rules can be
  tuned later without rewriting history.
- **Alerts stored before they are sent.** Delivery is best effort; the database row is the record.

## Limitations and what I would change at scale

- **Bucketing happens in Python.** Fine for a demo (tens of thousands of rows); at a million events
  an hour this has to move into SQL (`date_trunc` + `generate_series`) or a time-series store with
  continuous aggregates, and the per-template counters should live in Redis.
- **The baseline has no seasonality.** A plain mean over one hour means a service with a lunchtime
  traffic peak will alert at lunchtime every day. The fix is comparing against the same window
  yesterday, or an EWMA/quantile baseline per template.
- **Normalisation is regex rules, and rules do not generalise.** A new id shape needs a new rule,
  and rule order matters. A token-tree parser (Drain3) or an embedding clusterer would generalise
  better, at the cost of no longer being able to explain why two lines landed together. For a tool
  people have to trust during an incident, explainable wins by default.
- **Multi-line stack traces are ingested line by line**, so Python traceback frames become their own
  templates. Folding frames into the exception that follows would remove a lot of noise.
- **No retention policy.** `events` grows forever. A nightly delete by age, or daily partitions in
  Postgres, is the next thing to add.
- **Delivery is in-process and at-most-once.** A failed webhook is logged and the alert stays in the
  database; a queue with retries is the production answer.
- **Single process.** The tailer and the scanner are threads inside the API process. That is right
  for one host and wrong for many: they should be separate workers with a lock so only one scanner
  runs.

## Vendored frontend

`vendor.js` is React 18.3.1, ReactDOM 18.3.1 and htm 3.1.1 concatenated, so the dashboard runs with
no build step and no CDN. All three are MIT licensed.
