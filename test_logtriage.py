#!/usr/bin/env python3
"""Unit tests: `python -m unittest -v` (no extra dependencies)."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta

import logtriage as lt


class NormaliseTest(unittest.TestCase):
    def test_variable_parts_collapse(self):
        a = "OperationalError: connection pool exhausted (40/40 in use) at db/session.py:88"
        b = "OperationalError: connection pool exhausted (39/40 in use) at db/session.py:91"
        self.assertEqual(lt.normalise(a), lt.normalise(b))

    def test_different_errors_stay_apart(self):
        a = lt.normalise("PaymentGatewayTimeout: upstream did not respond in 5000ms")
        b = lt.normalise("OperationalError: connection pool exhausted (40/40 in use)")
        self.assertNotEqual(a, b)

    def test_identifiers_and_hosts(self):
        a = "order 10023 trace 9f2c1b3d4e5f6071 uuid 0f8fad5b-d9cb-469f-a165-70867728950e host 10.1.2.3"
        b = "order 55311 trace 1a2b3c4d5e6f7081 uuid 7c9e6679-7425-40de-944b-e07fc1f90ae7 host 10.9.9.9"
        self.assertEqual(lt.normalise(a), lt.normalise(b))

    def test_fingerprint_is_stable_across_requests(self):
        one = lt.fingerprint("ERROR", "api", lt.normalise("failed for order 1 at app.py:10"))
        two = lt.fingerprint("ERROR", "api", lt.normalise("failed for order 2 at app.py:99"))
        self.assertEqual(one, two)


class ParseTest(unittest.TestCase):
    def test_json_line(self):
        parsed = lt.parse_line(
            '{"ts":"2026-01-01T10:00:00Z","level":"error","service":"checkout","message":"boom"}'
        )
        self.assertEqual(parsed.level, "ERROR")
        self.assertEqual(parsed.service, "checkout")
        self.assertEqual(parsed.message, "boom")
        self.assertEqual(parsed.ts, datetime(2026, 1, 1, 10, 0, 0))

    def test_plain_line(self):
        parsed = lt.parse_line("2026-01-01T10:00:00.123Z WARN [auth] token expiring soon")
        self.assertEqual(parsed.level, "WARN")
        self.assertEqual(parsed.service, "auth")
        self.assertEqual(parsed.message, "token expiring soon")

    def test_python_logging_line(self):
        # Python's default format has no brackets around the logger name, so we
        # do not guess one: the whole tail stays the message.
        parsed = lt.parse_line("2026-01-01 10:00:00,500 ERROR worker job failed")
        self.assertEqual(parsed.level, "ERROR")
        self.assertEqual(parsed.service, "unknown")
        self.assertEqual(parsed.message, "worker job failed")

    def test_keyword_fallback(self):
        parsed = lt.parse_line("Traceback (most recent call last):")
        self.assertEqual(parsed.level, "ERROR")

    def test_blank_line_ignored(self):
        self.assertIsNone(lt.parse_line("   \n"))


class DetectTest(unittest.TestCase):
    def setUp(self):
        self.db = lt.Database("sqlite://")
        self.now = datetime(2026, 1, 1, 12, 2, 30)

    def _line(self, ts, message, service="checkout-api", level="ERROR"):
        return f"{ts.isoformat()}Z {level} [{service}] {message}"

    def _load(self, lines):
        lt.ingest_lines(self.db, lines)

    def test_spike_is_flagged_and_steady_error_is_not(self):
        lines = []
        # steady error: 10 per 5 minute window for the whole baseline
        for window in range(3):
            for i in range(10):
                ts = datetime(2026, 1, 1, 11, 45) + timedelta(minutes=5 * window, seconds=5 * i)
                lines.append(self._line(ts, "PaymentGatewayTimeout: upstream did not respond in 5000ms"))
        # ...and 10 in the current window: same rate, must not alert
        for i in range(10):
            ts = datetime(2026, 1, 1, 12, 0) + timedelta(seconds=8 * i)
            lines.append(self._line(ts, "PaymentGatewayTimeout: upstream did not respond in 5000ms"))

        # the incident: nothing before, 30 events now
        for i in range(30):
            ts = datetime(2026, 1, 1, 12, 0) + timedelta(seconds=4 * i)
            lines.append(self._line(ts, "OperationalError: connection pool exhausted (40/40 in use)"))
        self._load(lines)

        findings = lt.detect(self.db, now=self.now, baseline_windows=3)
        templates = [finding.template for finding in findings]
        self.assertTrue(any("connection pool" in t for t in templates), templates)
        self.assertFalse(any("PaymentGatewayTimeout" in t for t in templates), templates)
        spike = next(f for f in findings if "connection pool" in f.template)
        self.assertEqual(spike.kind, "new_template")
        self.assertEqual(spike.count, 30)

    def test_ramp_against_real_baseline_is_a_spike(self):
        lines = []
        # the template exists all along, quietly: 1 event per window
        for window in range(3):
            ts = datetime(2026, 1, 1, 11, 45) + timedelta(minutes=5 * window, seconds=30)
            lines.append(self._line(ts, "ReadOnlyError: READONLY you can't write against a read only replica"))
        # a burst in the current window
        for i in range(24):
            ts = datetime(2026, 1, 1, 12, 0) + timedelta(seconds=5 * i)
            lines.append(self._line(ts, "ReadOnlyError: READONLY you can't write against a read only replica"))
        self._load(lines)

        findings = lt.detect(self.db, now=self.now, baseline_windows=3)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].kind, "spike")
        self.assertGreater(findings[0].z_score, 3)

    def test_burst_is_seen_just_after_a_window_boundary(self):
        # Regression: with fixed 5-minute buckets the first seconds of a new
        # bucket are empty, so a burst that ended a minute ago was invisible
        # until the window filled up again. The window is rolling now.
        now = datetime(2026, 1, 1, 12, 5, 5)
        lines = []
        for i in range(30):
            ts = now - timedelta(seconds=120) + timedelta(seconds=3 * i)
            lines.append(self._line(ts, "OperationalError: connection pool exhausted (40/40 in use)"))
        self._load(lines)

        findings = lt.detect(self.db, now=now, baseline_windows=3)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].count, 30)

    def test_alerts_are_not_duplicated_for_the_same_window(self):
        lines = []
        for i in range(20):
            ts = datetime(2026, 1, 1, 12, 0) + timedelta(seconds=3 * i)
            lines.append(self._line(ts, "KeyError: 'customer_id' in handler"))
        self._load(lines)

        first = lt.run_detection(self.db, notify=False, now=self.now)
        second = lt.run_detection(self.db, notify=False, now=self.now)
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 0)


class QueryTemplatesTest(unittest.TestCase):
    """The filters behind the dashboard's search bar."""

    def setUp(self):
        self.db = lt.Database("sqlite://")
        base = datetime(2026, 1, 1, 11, 50)
        lines = []
        for i in range(12):
            ts = base + timedelta(seconds=i)
            lines.append(
                f"{ts.isoformat()}Z ERROR [checkout-api] OperationalError: connection pool exhausted "
                f"(40/40 in use) at db/session.py:88"
            )
            slow = base + timedelta(seconds=i + 30)
            lines.append(f"{slow.isoformat()}Z WARN [checkout-api] slow query took 1200ms on table orders")
        for i in range(4):
            ts = base + timedelta(seconds=i)
            lines.append(
                f"{ts.isoformat()}Z CRITICAL [webhook-relay] ReadOnlyError: READONLY You can't write "
                f"against a read only replica"
            )
            lines.append(f"{ts.isoformat()}Z INFO [auth-service] token refreshed for user u1234")
        lt.ingest_lines(self.db, lines)

    def test_service_filter(self):
        rows, matching, total = lt.query_templates(self.db, service="checkout-api")
        self.assertEqual({row.service for row in rows}, {"checkout-api"})
        self.assertEqual(matching, 2)
        self.assertEqual(total, 4)

    def test_level_filter_groups_error_levels(self):
        rows, matching, _ = lt.query_templates(self.db, level="error")
        self.assertEqual({row.level for row in rows}, {"ERROR", "CRITICAL"})
        self.assertEqual(matching, 2)

    def test_text_search_ignores_case(self):
        rows, matching, _ = lt.query_templates(self.db, q="POOL exhausted")
        self.assertEqual(matching, 1)
        self.assertIn("connection pool", rows[0].template)

    def test_filters_combine(self):
        rows, matching, _ = lt.query_templates(self.db, service="checkout-api", level="warn")
        self.assertEqual(matching, 1)
        self.assertEqual(rows[0].level, "WARN")

    def test_no_match_reports_zero_matching_and_a_real_total(self):
        rows, matching, total = lt.query_templates(self.db, q="nothing matches this")
        self.assertEqual(rows, [])
        self.assertEqual(matching, 0)
        self.assertGreater(total, 0)

    def test_sort_recent_puts_the_newest_template_first(self):
        rows, _, _ = lt.query_templates(self.db, sort="recent")
        self.assertIn("slow query", rows[0].template)

    def test_sort_name_is_alphabetical(self):
        rows, _, _ = lt.query_templates(self.db, sort="name")
        templates = [row.template for row in rows]
        self.assertEqual(templates, sorted(templates))

    def test_limit_caps_rows_but_not_the_counts(self):
        rows, matching, _ = lt.query_templates(self.db, limit=2)
        self.assertEqual(len(rows), 2)
        self.assertEqual(matching, 4)

    def test_service_summary_counts_templates_and_events(self):
        summary = {item["service"]: item for item in lt.service_summary(self.db)}
        self.assertEqual(summary["checkout-api"]["templates"], 2)
        self.assertEqual(summary["checkout-api"]["events"], 24)
        self.assertEqual(summary["auth-service"]["events"], 4)
        self.assertEqual(summary["auth-service"]["templates"], 1)

    def test_template_series_buckets_by_minute(self):
        rows, _, _ = lt.query_templates(self.db, q="pool exhausted")
        series = lt.template_series(self.db, rows[0].hash, minutes=60, now=datetime(2026, 1, 1, 12, 0, 0))
        self.assertEqual(len(series), 61)
        self.assertEqual(sum(point["count"] for point in series), 12)
        busiest = max(series, key=lambda point: point["count"])
        self.assertEqual(busiest["count"], 12)
        self.assertTrue(busiest["minute"].startswith("2026-01-01T11:50"))



if __name__ == "__main__":
    unittest.main(verbosity=2)
