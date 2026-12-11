#!/usr/bin/env python3
"""Generate a realistic demo log file and load it into the database.

The story the sample data tells, over the last 90 minutes:

  * four services doing ordinary work, a couple of slow queries, the odd 404
  * one recurring error that has been there all along at about 1 a minute
    (payment gateway timeouts) - this is the baseline noise, and it must NOT
    alert, or the detector is useless
  * a database connection pool slowly exhausting itself over the last four
    minutes: 4 events, then 11, then 26, then 40 a minute
  * a Redis replica going read-only two minutes ago, which is a brand new
    error shape and gets flagged as new rather than as a spike

Run it with `python seed.py`. It is idempotent in the sense that it appends a
new sample file each run; the database keeps whatever was ingested before.
"""

from __future__ import annotations

import json
import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

import logtriage as lt

BASE_DIR = Path(__file__).resolve().parent
SAMPLE_DIR = BASE_DIR / "samples"
SAMPLE_FILE = SAMPLE_DIR / "app.log"

MINUTES = 90
ORDERS = [str(10000 + i) for i in range(400)]
TRACE = lambda i: f"{random.getrandbits(64):016x}"  # noqa: E731 - short and local


def build_lines(seed: int = 7, end: datetime | None = None) -> list[str]:
    random.seed(seed)
    end = end or lt.utcnow()
    start = end - timedelta(minutes=MINUTES)
    lines: list[tuple[datetime, str]] = []

    def add(ts: datetime, line: str) -> None:
        lines.append((ts, line))

    # --- background traffic -------------------------------------------------
    for minute in range(MINUTES):
        base = start + timedelta(minutes=minute)
        # checkout-api: a JSON-emitting service, ~12 requests a minute
        for _ in range(random.randint(16, 26)):
            ts = base + timedelta(seconds=random.uniform(0, 59))
            order = random.choice(ORDERS)
            status = 200 if random.random() > 0.03 else random.choice([400, 404, 500])
            add(
                ts,
                json.dumps(
                    {
                        "ts": ts.isoformat() + "Z",
                        "level": "INFO" if status < 400 else ("WARN" if status == 404 else "ERROR"),
                        "service": "checkout-api",
                        "message": f"GET /api/orders/{order} {status} in {random.randint(3, 240)}ms",
                    }
                ),
            )
        # auth-service: plain text logs, ~5 a minute
        for _ in range(random.randint(3, 7)):
            ts = base + timedelta(seconds=random.uniform(0, 59))
            add(ts, f"{ts.isoformat()}Z INFO [auth-service] token refreshed for user u{random.randint(1000, 9999)}")
        # webhook-relay: plain text, ~4 a minute
        for _ in range(random.randint(4, 9)):
            ts = base + timedelta(seconds=random.uniform(0, 59))
            add(
                ts,
                f"{ts.isoformat()}Z INFO [webhook-relay] delivered event evt_{random.getrandbits(32):08x} "
                f"to merchant m{random.randint(1, 40)} in {random.randint(40, 900)}ms",
            )
        # slow query warning now and then
        if random.random() < 0.25:
            ts = base + timedelta(seconds=random.uniform(0, 59))
            add(
                ts,
                f"{ts.isoformat()}Z WARN [checkout-api] slow query took {random.randint(900, 2400)}ms "
                f"on table orders (rows={random.randint(20000, 90000)})",
            )

        # pool pressure building quietly before the ramp, so the incident has
        # a history to spike against instead of appearing out of nowhere
        if minute >= 78 and random.random() < 0.6:
            ts = base + timedelta(seconds=random.uniform(0, 59))
            add(
                ts,
                f"{ts.isoformat()}Z ERROR [checkout-api] OperationalError: connection pool exhausted "
                f"({random.randint(38, 40)}/40 in use, waiting {random.randint(1, 30)}s) "
                f"at db/session.py:{random.randint(80, 96)}",
            )

        # --- the steady background error: ~1 a minute, all 90 minutes -------
        if random.random() < 0.85:
            ts = base + timedelta(seconds=random.uniform(0, 59))
            add(
                ts,
                f"{ts.isoformat()}Z ERROR [payments-worker] PaymentGatewayTimeout: upstream did not respond "
                f"in 5000ms (order {random.choice(ORDERS)}, attempt 1/2) at gateway/client.py:{random.randint(40, 60)}",
            )

    # --- incident 1: connection pool exhaustion, ramping in the last 4 min --
    ramp = {86: 4, 87: 11, 88: 26, 89: 40}
    for minute, count in ramp.items():
        base = start + timedelta(minutes=minute)
        for _ in range(count):
            ts = base + timedelta(seconds=random.uniform(0, 59))
            add(
                ts,
                f"{ts.isoformat()}Z ERROR [checkout-api] OperationalError: connection pool exhausted "
                f"({random.randint(38, 40)}/40 in use, waiting {random.randint(1, 30)}s) "
                f"at db/session.py:{random.randint(80, 96)}",
            )

    # --- incident 2: redis replica went read-only, last 2 min --------------
    for minute in (88, 89):
        base = start + timedelta(minutes=minute)
        for _ in range(random.randint(6, 12)):
            ts = base + timedelta(seconds=random.uniform(0, 59))
            add(
                ts,
                f"{ts.isoformat()}Z CRITICAL [webhook-relay] ReadOnlyError: READONLY You can't write against "
                f"a read only replica. (cmd=SET, key=evt:{random.getrandbits(32):08x})",
            )

    lines.sort(key=lambda item: item[0])
    return [line for _, line in lines]


def main() -> int:
    SAMPLE_DIR.mkdir(parents=True, exist_ok=True)
    lines = build_lines()
    SAMPLE_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"wrote {len(lines):,} lines to {SAMPLE_FILE.relative_to(BASE_DIR)}")

    db = lt.Database()
    result = lt.ingest_lines(db, lines)
    print(
        f"ingested {result['ingested']:,} events, "
        f"{result['new_templates']} templates, skipped {result['skipped']}"
    )

    alerts = lt.run_detection(db)
    print(f"detector raised {len(alerts)} alert(s) on the seeded data")
    for alert in alerts:
        print(f"  [{alert.kind:12}] {alert.summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
