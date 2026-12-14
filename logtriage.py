#!/usr/bin/env python3
"""logtriage - log triage and root-cause analyzer.

Reads application logs (a directory of files, a single file, or lines POSTed to
/api/ingest), collapses every message into a template by stripping the parts
that vary from run to run, stores the events, and flags the templates whose
error rate jumps above their own recent baseline.

The second half is the point. During an incident nobody needs another log
viewer: they need to know which of forty thousand lines is new, or suddenly
ten times louder than it was an hour ago.

Sections
  1. config        2. storage       3. parsing
  4. normalisation 5. ingestion     6. detection
  7. alerting      8. HTTP API      9. entrypoint
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import statistics
import threading
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    create_engine,
    desc,
    func,
    select,
    text as sql_text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

LOG = logging.getLogger("logtriage")

BASE_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# 1. config - everything tunable lives here, all overridable from the env
# ---------------------------------------------------------------------------

DATABASE_URL = os.environ.get("DATABASE_URL") or f"sqlite:///{BASE_DIR / 'data' / 'logtriage.db'}"
WATCH_DIR = os.environ.get("WATCH_DIR", str(BASE_DIR / "samples"))
SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "").strip()

# Detection window and baseline. The "current window" is the last
# WINDOW_SECONDS of logs; the baseline is the BASELINE_WINDOWS windows before
# it. Five minute windows over an hour of history: long enough that a single
# retry storm does not move the mean, short enough that "normal" follows the
# day's traffic instead of a week-old average.
WINDOW_SECONDS = int(os.environ.get("WINDOW_SECONDS", "300"))
BASELINE_WINDOWS = int(os.environ.get("BASELINE_WINDOWS", "12"))
SPIKE_Z = float(os.environ.get("SPIKE_Z", "3.0"))
SPIKE_MIN_COUNT = int(os.environ.get("SPIKE_MIN_COUNT", "5"))
SCAN_INTERVAL_SECONDS = int(os.environ.get("SCAN_INTERVAL_SECONDS", "30"))
TAIL_POLL_SECONDS = float(os.environ.get("TAIL_POLL_SECONDS", "1.0"))

ERROR_LEVELS = ("ERROR", "FATAL", "CRITICAL")

LEVEL_ALIASES = {
    "TRACE": "TRACE",
    "DEBUG": "DEBUG",
    "INFO": "INFO",
    "NOTICE": "INFO",
    "WARN": "WARN",
    "WARNING": "WARN",
    "ERR": "ERROR",
    "ERROR": "ERROR",
    "SEVERE": "ERROR",
    "FATAL": "FATAL",
    "CRIT": "CRITICAL",
    "CRITICAL": "CRITICAL",
}


def utcnow() -> datetime:
    """Naive UTC. Every timestamp in this app is UTC and stored without tzinfo
    so SQLite and Postgres behave identically."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.replace(microsecond=0).isoformat() + "Z"


def floor_to(dt: datetime, seconds: int) -> datetime:
    epoch = int(dt.replace(tzinfo=timezone.utc).timestamp())
    return datetime.fromtimestamp(epoch - epoch % seconds, tz=timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# 2. storage - two tables that matter (events, templates) plus alerts
# ---------------------------------------------------------------------------


class Base(DeclarativeBase):
    pass


class Event(Base):
    """One log line, parsed and normalised."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, index=True)
    level: Mapped[str] = mapped_column(String(16), index=True)
    service: Mapped[str] = mapped_column(String(64), default="unknown", index=True)
    message: Mapped[str] = mapped_column(Text)
    template_hash: Mapped[str] = mapped_column(String(40), index=True)
    __table_args__ = (Index("ix_events_tpl_ts", "template_hash", "ts"),)


class Template(Base):
    """A cluster: one normalised message shape, plus roll-up counters."""

    __tablename__ = "templates"

    hash: Mapped[str] = mapped_column(String(40), primary_key=True)
    level: Mapped[str] = mapped_column(String(16))
    service: Mapped[str] = mapped_column(String(64))
    template: Mapped[str] = mapped_column(Text)
    example: Mapped[str] = mapped_column(Text)
    count: Mapped[int] = mapped_column(Integer, default=0)
    first_seen: Mapped[datetime] = mapped_column(DateTime)
    last_seen: Mapped[datetime] = mapped_column(DateTime)


class Alert(Base):
    """A detection result: either a rate spike or a brand new error shape."""

    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    template_hash: Mapped[str] = mapped_column(String(40), index=True)
    template: Mapped[str] = mapped_column(Text)
    level: Mapped[str] = mapped_column(String(16))
    service: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(24))  # spike | new_template
    window_start: Mapped[datetime] = mapped_column(DateTime)
    count: Mapped[int] = mapped_column(Integer)
    baseline_mean: Mapped[float] = mapped_column(Float)
    baseline_std: Mapped[float] = mapped_column(Float)
    z_score: Mapped[float] = mapped_column(Float)
    summary: Mapped[str] = mapped_column(Text)
    channel: Mapped[str] = mapped_column(String(24), default="none")
    delivered: Mapped[bool] = mapped_column(Boolean, default=False)


class Database:
    def __init__(self, url: str = DATABASE_URL):
        kwargs: dict = {"future": True}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        self.url = url
        self.engine = create_engine(url, **kwargs)
        if url.startswith("sqlite"):
            with self.engine.connect() as conn:
                # WAL lets the tailer write while requests read.
                conn.execute(sql_text("PRAGMA journal_mode=WAL"))
                conn.execute(sql_text("PRAGMA synchronous=NORMAL"))
        Base.metadata.create_all(self.engine)
        self._factory = sessionmaker(self.engine, expire_on_commit=False, future=True)

    @contextmanager
    def session(self) -> Iterator[Session]:
        session = self._factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()


# ---------------------------------------------------------------------------
# 3. parsing - raw line in, (ts, level, service, message) out
# ---------------------------------------------------------------------------

PLAIN_RE = re.compile(
    r"^\s*\[?(?P<ts>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d{1,6})?(?:Z|[+-]\d{2}:?\d{2})?)\]?\s+"
    r"(?P<level>TRACE|DEBUG|INFO|NOTICE|WARN|WARNING|ERROR|ERR|FATAL|CRITICAL|CRIT|SEVERE)\b\s*"
    r"(?:\[(?P<service>[^\]]{1,64})\]\s*)?"
    r"(?P<msg>.*)$",
    re.IGNORECASE,
)

KEYWORD_LEVEL = (
    (re.compile(r"\b(fatal|critical|panic)\b", re.I), "FATAL"),
    (re.compile(r"\b(error|exception|traceback|failed|failure)\b", re.I), "ERROR"),
    (re.compile(r"\b(warn|warning|deprecated)\b", re.I), "WARN"),
)

TS_KEYS = ("ts", "time", "timestamp", "@timestamp", "datetime", "date")
LEVEL_KEYS = ("level", "severity", "lvl", "loglevel", "log_level")
MSG_KEYS = ("message", "msg", "event", "text", "log")
SERVICE_KEYS = ("service", "app", "logger", "component", "name", "source")


@dataclass(slots=True)
class ParsedLine:
    ts: datetime
    level: str
    service: str
    message: str


def parse_timestamp(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        # epoch seconds or milliseconds
        seconds = float(value)
        if seconds > 1e11:
            seconds /= 1000.0
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc).replace(tzinfo=None)
        except (OverflowError, OSError, ValueError):
            return None
    raw = str(value).strip().replace(",", ".")
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    # +0530 -> +05:30
    if re.search(r"[+-]\d{4}$", raw):
        raw = raw[:-5] + raw[-5:-2] + ":" + raw[-2:]
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def guess_level(message: str) -> str:
    for pattern, level in KEYWORD_LEVEL:
        if pattern.search(message):
            return level
    return "INFO"


def parse_line(raw: str, now: datetime | None = None) -> ParsedLine | None:
    """Parse one line. JSON lines first, then the common timestamp/level text
    layout, then a keyword guess. Returns None only for blank lines."""
    line = raw.rstrip("\n")
    if not line.strip():
        return None
    now = now or utcnow()

    stripped = line.strip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            ts = next((parse_timestamp(payload[k]) for k in TS_KEYS if k in payload), None)
            level = next((LEVEL_ALIASES.get(str(payload[k]).upper(), "") for k in LEVEL_KEYS if k in payload), "")
            message = next((str(payload[k]) for k in MSG_KEYS if k in payload), None)
            service = next((str(payload[k]) for k in SERVICE_KEYS if k in payload), "unknown")
            if message is not None:
                return ParsedLine(
                    ts=ts or now,
                    level=level or guess_level(message),
                    service=service[:64],
                    message=message,
                )

    match = PLAIN_RE.match(line)
    if match:
        return ParsedLine(
            ts=parse_timestamp(match.group("ts")) or now,
            level=LEVEL_ALIASES.get(match.group("level").upper(), "INFO"),
            service=(match.group("service") or "unknown")[:64],
            message=match.group("msg").strip(),
        )

    return ParsedLine(ts=now, level=guess_level(line), service="unknown", message=line.strip())


# ---------------------------------------------------------------------------
# 4. normalisation - the part that decides what "the same error" means
# ---------------------------------------------------------------------------

# Order matters: the specific shapes have to go before the generic number rule,
# otherwise "10.1.2.3" becomes "<n>.<n>.<n>.<n>" and two different hosts look
# identical for the wrong reason.
NORMALISE_RULES: list[tuple[re.Pattern[str], str]] = [
    # ISO timestamps embedded in the message body
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"), "<ts>"),
    # UUIDs
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<uuid>"),
    # hex pointers
    (re.compile(r"\b0x[0-9a-fA-F]+\b"), "<addr>"),
    # hex ids of 8+ chars with at least one digit, including ones glued to a
    # prefix ("evt_a1b2c3d4"), so they collapse; ordinary words that happen to
    # use only a-f ("accede") have no digit and stay
    (re.compile(r"(?<![0-9a-fA-F])(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{8,}(?![0-9a-fA-F])"), "<hex>"),
    # ipv4 with optional port
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<ip>"),
    # emails and urls
    (re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"), "<email>"),
    (re.compile(r"https?://\S+"), "<url>"),
    # durations / sizes: "120ms", "1.5 s", "42MB"
    (re.compile(r"\b\d+(?:\.\d+)?\s?(?:ms|us|µs|ns|s|m|h|kb|mb|gb|kib|mib|gib)\b", re.I), "<num><unit>"),
    # file paths, including traceback frames: File "/srv/app/x.py", line 12
    (re.compile(r"(?:[A-Za-z]:)?(?:/[\w.@+-]+){2,}/?"), "<path>"),
    (re.compile(r"\bline \d+\b"), "line <n>"),
    # thread / process identifiers
    (re.compile(r"\b(?:pid|tid|thread)[=: ]\d+\b", re.I), "pid=<n>"),
    # short prefixed ids: u9236, m12, ab77 - keep the prefix, drop the counter
    (re.compile(r"\b([A-Za-z]{1,2})\d{1,}\b"), r"\1<n>"),
    # anything numeric left over
    (re.compile(r"\b\d+(?:\.\d+)?\b"), "<n>"),
    (re.compile(r"\s+"), " "),
]


def normalise(message: str) -> str:
    """Strip the variable parts of a message, keep the shape.

    "connection pool exhausted (40/40 in use) at db/session.py:88" and
    "connection pool exhausted (39/40 in use) at db/session.py:91" both become
    "connection pool exhausted (<n>/<n> in use) at <path>:<n>", so they count as
    one cluster instead of two.
    """
    out = message.strip()
    for pattern, replacement in NORMALISE_RULES:
        out = pattern.sub(replacement, out)
    return out.strip()[:1000]


def fingerprint(level: str, service: str, template: str) -> str:
    return hashlib.sha1(f"{level}|{service}|{template}".encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 5. ingestion - one code path for the file tailer, the seed script and the API
# ---------------------------------------------------------------------------


def ingest_lines(db: Database, lines: Sequence[str], now: datetime | None = None) -> dict:
    parsed = 0
    skipped = 0
    new_templates = 0
    events: list[Event] = []
    cache: dict[str, Template] = {}

    with db.session() as session:
        for raw in lines:
            item = parse_line(raw, now=now)
            if item is None:
                skipped += 1
                continue
            template = normalise(item.message)
            digest = fingerprint(item.level, item.service, template)

            row = cache.get(digest)
            if row is None:
                row = session.get(Template, digest)
                if row is None:
                    row = Template(
                        hash=digest,
                        level=item.level,
                        service=item.service,
                        template=template,
                        example=item.message[:2000],
                        count=0,
                        first_seen=item.ts,
                        last_seen=item.ts,
                    )
                    session.add(row)
                    new_templates += 1
                cache[digest] = row

            row.count += 1
            if item.ts < row.first_seen:
                row.first_seen = item.ts
            if item.ts > row.last_seen:
                row.last_seen = item.ts

            events.append(
                Event(
                    ts=item.ts,
                    level=item.level,
                    service=item.service,
                    message=item.message[:4000],
                    template_hash=digest,
                )
            )
            parsed += 1

        if events:
            session.add_all(events)

    return {"ingested": parsed, "skipped": skipped, "new_templates": new_templates}


class LogTailer(threading.Thread):
    """Polls a directory for *.log files and ingests whatever was appended.

    Starts at end-of-file on first sight, like `tail -f`: the seed script has
    already loaded the history, so replaying it would double count.
    """

    def __init__(self, db: Database, directory: str, poll_seconds: float = TAIL_POLL_SECONDS):
        super().__init__(name="log-tailer", daemon=True)
        self.db = db
        self.directory = Path(directory)
        self.poll_seconds = poll_seconds
        self._stop = threading.Event()
        self._offsets: dict[Path, int] = {}
        self._primed: set[Path] = set()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        LOG.info("tailing %s every %.1fs", self.directory, self.poll_seconds)
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception:  # keep the tailer alive; a bad file must not kill it
                LOG.exception("tailer poll failed")
            self._stop.wait(self.poll_seconds)

    def poll_once(self) -> dict:
        total = {"ingested": 0, "skipped": 0, "new_templates": 0}
        if not self.directory.exists():
            return total
        for path in sorted(self.directory.glob("*.log")):
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if path not in self._primed:
                # skip whatever is already there
                self._offsets[path] = size
                self._primed.add(path)
                continue
            offset = self._offsets.get(path, 0)
            if size < offset:  # truncated or rotated
                offset = 0
            if size == offset:
                continue
            with path.open("rb") as handle:
                handle.seek(offset)
                data = handle.read()
            end = data.rfind(b"\n")
            if end == -1:
                continue  # partial line, wait for the newline
            data = data[: end + 1]
            self._offsets[path] = offset + len(data)
            result = ingest_lines(self.db, data.decode("utf-8", "replace").splitlines())
            for key in total:
                total[key] += result[key]
        return total


# ---------------------------------------------------------------------------
# 6. detection - rolling baseline, z score, two kinds of alert
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Finding:
    template_hash: str
    template: str
    level: str
    service: str
    kind: str
    window_start: datetime
    count: int
    baseline_mean: float
    baseline_std: float
    z_score: float
    summary: str


def detect(
    db: Database,
    now: datetime | None = None,
    window_seconds: int = WINDOW_SECONDS,
    baseline_windows: int = BASELINE_WINDOWS,
    z_threshold: float = SPIKE_Z,
    min_count: int = SPIKE_MIN_COUNT,
) -> list[Finding]:
    """Compare the last window against the same template's own history.

    Per template, not per service: a service going quiet should not hide an
    error that got ten times louder, and a busy service should not alert on
    everything because it is busy.

    z = (count - mean) / max(std, 1.0). The std floor stops a template that has
    been perfectly steady (std 0) from producing an infinite score on its first
    extra event, and the min_count floor stops single events alerting.
    """
    now = now or utcnow()
    # A rolling window rather than a fixed 5-minute bucket: with bucketed
    # windows the detector is blind for the first seconds of every window,
    # because the new bucket starts empty. Rolling always judges a full window.
    window_start = now - timedelta(seconds=window_seconds)
    baseline_start = window_start - timedelta(seconds=window_seconds * baseline_windows)

    with db.session() as session:
        rows = session.execute(
            select(Event.template_hash, Event.ts).where(
                Event.ts > baseline_start,
                Event.ts <= now,
                Event.level.in_(ERROR_LEVELS),
            )
        ).all()

        buckets: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
        for template_hash, ts in rows:
            index = int((ts - baseline_start).total_seconds() // window_seconds)
            buckets[template_hash][index] += 1

        if not buckets:
            return []

        templates = {
            row.hash: row
            for row in session.execute(
                select(Template).where(Template.hash.in_(list(buckets)))
            ).scalars()
        }

        current_index = baseline_windows  # index of the window we are judging
        findings: list[Finding] = []
        for template_hash, per_bucket in buckets.items():
            current = per_bucket.get(current_index, 0)
            if current < min_count:
                continue
            history = [per_bucket.get(i, 0) for i in range(baseline_windows)]
            history_total = sum(history)
            mean = history_total / baseline_windows
            std = statistics.pstdev(history) if baseline_windows > 1 else 0.0
            z = (current - mean) / max(std, 1.0)

            if history_total == 0:
                kind = "new_template"
                z = float(current)
            elif z >= z_threshold:
                kind = "spike"
            else:
                continue

            template_row = templates.get(template_hash)
            template_text = template_row.template if template_row else "(unknown template)"
            service = template_row.service if template_row else "unknown"
            level = template_row.level if template_row else "ERROR"
            findings.append(
                Finding(
                    template_hash=template_hash,
                    template=template_text,
                    level=level,
                    service=service,
                    kind=kind,
                    window_start=window_start,
                    count=current,
                    baseline_mean=mean,
                    baseline_std=std,
                    z_score=z,
                    summary=summarise(kind, service, template_text, current, mean, z, window_seconds),
                )
            )

    findings.sort(key=lambda f: (f.kind != "new_template", -f.count))
    return findings


def summarise(kind: str, service: str, template: str, count: int, mean: float, z: float, window_seconds: int) -> str:
    window = f"{window_seconds // 60} min" if window_seconds >= 60 else f"{window_seconds}s"
    snippet = template if len(template) <= 140 else template[:137] + "..."
    if kind == "new_template":
        return f"{service}: new error shape, {count} events in the last {window} (never seen before) - {snippet}"
    return (
        f"{service}: {count} events in the last {window} against a baseline of "
        f"{mean:.1f} per {window} (z={z:.1f}) - {snippet}"
    )


def persist_findings(db: Database, findings: Iterable[Finding], notify: bool = True) -> list[Alert]:
    """Store new alerts, skipping any we already raised for the same window."""
    saved: list[Alert] = []
    # Rolling windows move every scan, so dedupe on "raised for this template in
    # the last window" rather than on an exact window start.
    since = utcnow() - timedelta(seconds=WINDOW_SECONDS)
    with db.session() as session:
        for finding in findings:
            exists = session.execute(
                select(Alert.id).where(
                    Alert.template_hash == finding.template_hash,
                    Alert.kind == finding.kind,
                    Alert.created_at >= since,
                )
            ).first()
            if exists:
                continue
            alert = Alert(
                created_at=utcnow(),
                template_hash=finding.template_hash,
                template=finding.template,
                level=finding.level,
                service=finding.service,
                kind=finding.kind,
                window_start=finding.window_start,
                count=finding.count,
                baseline_mean=finding.baseline_mean,
                baseline_std=finding.baseline_std,
                z_score=finding.z_score,
                summary=finding.summary,
                channel="none",
                delivered=False,
            )
            session.add(alert)
            session.flush()
            saved.append(alert)
            if notify:
                channel, delivered = deliver(alert)
                alert.channel = channel
                alert.delivered = delivered
    return saved


# ---------------------------------------------------------------------------
# 7. alerting - Slack webhook when configured, a local outbox otherwise
# ---------------------------------------------------------------------------


def slack_text(alert: Alert) -> str:
    icon = ":rotating_light:" if alert.kind == "spike" else ":new:"
    heading = "Error spike" if alert.kind == "spike" else "New error shape"
    return (
        f"{icon} *{heading}* in `{alert.service}`\n"
        f"*{alert.count} events* in the last {WINDOW_SECONDS // 60} min "
        f"(baseline {alert.baseline_mean:.1f}, z={alert.z_score:.1f})\n"
        f"```{alert.template[:600]}```"
    )


def deliver(alert: Alert) -> tuple[str, bool]:
    if SLACK_WEBHOOK_URL:
        try:
            response = httpx.post(SLACK_WEBHOOK_URL, json={"text": slack_text(alert)}, timeout=5.0)
            ok = 200 <= response.status_code < 300
            if not ok:
                LOG.warning("slack returned %s: %s", response.status_code, response.text[:200])
            return "slack", ok
        except Exception as exc:
            LOG.warning("slack delivery failed: %s", exc)
            return "slack", False

    # No webhook configured: keep the payload so the demo is inspectable.
    outbox = BASE_DIR / "data" / "slack_outbox.jsonl"
    outbox.parent.mkdir(parents=True, exist_ok=True)
    with outbox.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"ts": iso(utcnow()), "text": slack_text(alert)}) + "\n")
    return "outbox", True


def run_detection(db: Database, notify: bool = True, now: datetime | None = None) -> list[Alert]:
    findings = detect(db, now=now)
    return persist_findings(db, findings, notify=notify)


# ---------------------------------------------------------------------------
# 7b. queries - shared by the API and the tests
# ---------------------------------------------------------------------------


def query_templates(
    db: Database,
    q: str | None = None,
    level: str | None = None,
    service: str | None = None,
    sort: str = "volume",
    limit: int = 100,
) -> tuple[list[Template], int, int]:
    """Filtered template list plus (matching count, total count).

    Kept out of the route handler so the filters can be tested against a real
    database without going through HTTP.
    """
    filters = []
    if q and q.strip():
        filters.append(Template.template.ilike(f"%{q.strip()}%"))
    if level and level.strip():
        key = level.strip().lower()
        if key in ("error", "errors"):
            filters.append(Template.level.in_(ERROR_LEVELS))
        else:
            filters.append(Template.level == key.upper())
    if service and service.strip():
        filters.append(Template.service == service.strip())

    order = {
        "volume": desc(Template.count),
        "recent": desc(Template.last_seen),
        "name": Template.template.asc(),
    }.get(sort, desc(Template.count))

    with db.session() as session:
        rows = session.execute(
            select(Template).where(*filters).order_by(order).limit(limit)
        ).scalars().all()
        matching = session.execute(select(func.count()).select_from(Template).where(*filters)).scalar_one()
        total = session.execute(select(func.count()).select_from(Template)).scalar_one()
    return list(rows), int(matching), int(total)


def service_summary(db: Database) -> list[dict]:
    """Every service we have seen, with how many templates and events it has."""
    with db.session() as session:
        rows = session.execute(
            select(Template.service, func.count(), func.coalesce(func.sum(Template.count), 0))
            .group_by(Template.service)
            .order_by(desc(func.coalesce(func.sum(Template.count), 0)))
        ).all()
    return [{"service": service, "templates": int(templates), "events": int(events)} for service, templates, events in rows]


def template_series(db: Database, template_hash: str, minutes: int = 60, now: datetime | None = None) -> list[dict]:
    """Per-minute event counts for one template, so the drawer can show its shape."""
    now = now or utcnow()
    start = floor_to(now - timedelta(minutes=minutes), 60)
    with db.session() as session:
        stamps = session.execute(
            select(Event.ts).where(Event.template_hash == template_hash, Event.ts >= start)
        ).scalars().all()

    buckets = {start + timedelta(minutes=index): 0 for index in range(minutes + 1)}
    for stamp in stamps:
        key = floor_to(stamp, 60)
        if key in buckets:
            buckets[key] += 1
    return [{"minute": iso(minute), "count": count} for minute, count in sorted(buckets.items())]


# ---------------------------------------------------------------------------
# 8. HTTP API + dashboard
# ---------------------------------------------------------------------------

app = FastAPI(title="logtriage", version="1.0.0")
db = Database()

STATIC_FILES = {"index.html", "app.js", "styles.css", "vendor.js"}


class IngestRequest(BaseModel):
    lines: list[str] | None = None
    text: str | None = None


def alert_json(alert: Alert) -> dict:
    return {
        "id": alert.id,
        "created_at": iso(alert.created_at),
        "template_hash": alert.template_hash,
        "template": alert.template,
        "level": alert.level,
        "service": alert.service,
        "kind": alert.kind,
        "count": alert.count,
        "baseline_mean": round(alert.baseline_mean, 2),
        "baseline_std": round(alert.baseline_std, 2),
        "z_score": round(alert.z_score, 2),
        "summary": alert.summary,
        "channel": alert.channel,
        "delivered": alert.delivered,
    }


@app.get("/api/health")
def api_health() -> dict:
    return {"status": "ok", "time": iso(utcnow()), "database": db.url.split("://")[0]}


@app.get("/api/overview")
def api_overview(minutes: int = Query(60, ge=5, le=1440), top: int = Query(8, ge=1, le=50)) -> dict:
    now = utcnow()
    start = now - timedelta(minutes=minutes)
    bucket = timedelta(minutes=1)

    with db.session() as session:
        rows = session.execute(select(Event.ts, Event.level).where(Event.ts >= start)).all()

        series: dict[datetime, dict[str, int]] = {}
        cursor = floor_to(start, 60)
        while cursor <= now:
            series[cursor] = {"total": 0, "errors": 0}
            cursor += bucket

        totals = {"events": 0, "errors": 0, "warns": 0, "info": 0}
        for ts, level in rows:
            key = floor_to(ts, 60)
            point = series.get(key)
            if point is None:
                continue
            point["total"] += 1
            totals["events"] += 1
            if level in ERROR_LEVELS:
                point["errors"] += 1
                totals["errors"] += 1
            elif level == "WARN":
                totals["warns"] += 1
            else:
                totals["info"] += 1

        top_rows = session.execute(
            select(Event.template_hash, func.count().label("count"))
            .where(Event.ts >= start)
            .group_by(Event.template_hash)
            .order_by(desc("count"))
            .limit(top)
        ).all()
        hashes = [row[0] for row in top_rows]
        template_rows = {
            row.hash: row
            for row in session.execute(select(Template).where(Template.hash.in_(hashes))).scalars()
        }

        alerts = session.execute(select(Alert).order_by(Alert.created_at.desc()).limit(10)).scalars().all()
        template_count = session.execute(select(func.count()).select_from(Template)).scalar_one()
        alert_count = session.execute(select(func.count()).select_from(Alert)).scalar_one()

    services = service_summary(db)

    top_templates = []
    for template_hash, count in top_rows:
        row = template_rows.get(template_hash)
        if row is None:
            continue
        top_templates.append(
            {
                "hash": row.hash,
                "template": row.template,
                "level": row.level,
                "service": row.service,
                "count": count,
                "count_total": row.count,
                "last_seen": iso(row.last_seen),
            }
        )

    return {
        "generated_at": iso(now),
        "window_minutes": minutes,
        "totals": {**totals, "templates": template_count, "alerts": alert_count},
        "series": [
            {"minute": iso(minute), "total": point["total"], "errors": point["errors"]}
            for minute, point in sorted(series.items())
        ],
        "top_templates": top_templates,
        "services": services,
        "alerts": [alert_json(alert) for alert in alerts],
        "detection": {
            "window_seconds": WINDOW_SECONDS,
            "baseline_windows": BASELINE_WINDOWS,
            "z_threshold": SPIKE_Z,
            "min_count": SPIKE_MIN_COUNT,
            "slack": "webhook" if SLACK_WEBHOOK_URL else "local outbox",
        },
    }


@app.get("/api/templates")
def api_templates(
    limit: int = Query(100, ge=1, le=500),
    q: str | None = None,
    level: str | None = None,
    service: str | None = None,
    sort: str = Query("volume"),
) -> dict:
    rows, matching, total = query_templates(db, q=q, level=level, service=service, sort=sort, limit=limit)
    return {
        "templates": [
            {
                "hash": row.hash,
                "template": row.template,
                "level": row.level,
                "service": row.service,
                "count": row.count,
                "first_seen": iso(row.first_seen),
                "last_seen": iso(row.last_seen),
            }
            for row in rows
        ],
        "matching": matching,
        "total": total,
        "filters": {"q": q or "", "level": level or "", "service": service or "", "sort": sort},
    }


@app.get("/api/templates/{template_hash}")
def api_template_detail(template_hash: str, limit: int = Query(20, ge=1, le=200)) -> dict:
    with db.session() as session:
        row = session.get(Template, template_hash)
        if row is None:
            raise HTTPException(status_code=404, detail="unknown template")
        events = session.execute(
            select(Event)
            .where(Event.template_hash == template_hash)
            .order_by(Event.ts.desc())
            .limit(limit)
        ).scalars().all()
    return {
        "hash": row.hash,
        "template": row.template,
        "level": row.level,
        "service": row.service,
        "count": row.count,
        "first_seen": iso(row.first_seen),
        "last_seen": iso(row.last_seen),
        "series": template_series(db, template_hash, minutes=60),
        "examples": [{"ts": iso(event.ts), "message": event.message} for event in events],
    }


@app.get("/api/alerts")
def api_alerts(limit: int = Query(20, ge=1, le=200)) -> dict:
    with db.session() as session:
        rows = session.execute(select(Alert).order_by(Alert.created_at.desc()).limit(limit)).scalars().all()
    return {"alerts": [alert_json(row) for row in rows]}


@app.post("/api/scan")
def api_scan() -> dict:
    alerts = run_detection(db)
    return {"raised": len(alerts), "alerts": [alert_json(alert) for alert in alerts]}


@app.post("/api/ingest")
def api_ingest(request: IngestRequest) -> dict:
    lines = list(request.lines or [])
    if request.text:
        lines.extend(request.text.splitlines())
    if not lines:
        raise HTTPException(status_code=400, detail="send lines or text")
    if len(lines) > 5000:
        raise HTTPException(status_code=413, detail="max 5000 lines per request")
    return ingest_lines(db, lines)


@app.post("/api/demo/burst")
def api_demo_burst(count: int = Query(140, ge=10, le=2000)) -> dict:
    """Append a fresh incident to the log stream so the detector has something
    to catch during a demo. Writes through the normal ingestion path."""
    now = utcnow()
    lines: list[str] = []
    for i in range(count):
        ts = now - timedelta(seconds=int((count - i) * 1.6))
        order = 90000 + i * 7
        message = (
            f"UpstreamTimeoutError: payments-gw did not respond within 5000ms "
            f"(attempt 3/3, order {order}, trace {hashlib.sha1(str(i).encode()).hexdigest()[:16]}) "
            f"at gateway/upstream.py:{100 + i % 20}"
        )
        lines.append(f"{ts.isoformat()}Z ERROR [payments-worker] {message}")
    result = ingest_lines(db, lines)
    alerts = run_detection(db)
    return {
        "ingested": result,
        "raised": len(alerts),
        "alerts": [alert_json(alert) for alert in alerts],
    }


@app.get("/")
def index() -> FileResponse:
    return FileResponse(BASE_DIR / "index.html")


@app.get("/{name}")
def static_asset(name: str) -> FileResponse:
    if name not in STATIC_FILES:
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(BASE_DIR / name)


def _scan_loop(stop: threading.Event) -> None:
    LOG.info("scanner running every %ss", SCAN_INTERVAL_SECONDS)
    while not stop.is_set():
        try:
            raised = run_detection(db)
            if raised:
                LOG.warning("raised %d alert(s): %s", len(raised), raised[0].summary)
        except Exception:
            LOG.exception("scan failed")
        stop.wait(SCAN_INTERVAL_SECONDS)


@app.on_event("startup")
def _startup() -> None:
    app.state.tailer = None
    app.state.scanner_stop = threading.Event()
    if WATCH_DIR and Path(WATCH_DIR).is_dir():
        tailer = LogTailer(db, WATCH_DIR)
        tailer.start()
        app.state.tailer = tailer
    threading.Thread(target=_scan_loop, args=(app.state.scanner_stop,), name="scanner", daemon=True).start()


@app.on_event("shutdown")
def _shutdown() -> None:
    tailer = getattr(app.state, "tailer", None)
    if tailer is not None:
        tailer.stop()
    stop = getattr(app.state, "scanner_stop", None)
    if stop is not None:
        stop.set()


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("PORT", "8000")), log_level="info")


if __name__ == "__main__":
    main()
