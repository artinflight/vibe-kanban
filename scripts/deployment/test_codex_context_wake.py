"""Closed fixtures only. No live owner, service invocation or connector."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid

import codex_context_wake as wake


def load(path):
    return json.loads(path.read_text())


class WakeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = wake.END + 1500
        self.service = dict(ActiveState="inactive", Result="success", ExecMainCode="1",
                            ExecMainStatus="0", InvocationID=uuid.uuid4().hex,
                            ExecMainStartTimestamp=self.stamp(self.now - 20),
                            ExecMainExitTimestamp=self.stamp(self.now - 1))
        self.records = {}
        for day in wake.BASE + wake.DAYS:
            row = {"day": day, "ordinary": {"requests": 10}, "review": {}, "other": {},
                   "account": {"samples": 2}, "unplaced_in_scan": 0}
            self.records[day] = row
            self.save(day + ".json", json.dumps(row))
        baseline = wake.metrics.summarize(self.records[d] for d in wake.BASE)
        self.report = dict(baseline_dates=wake.BASE, observed_dates=wake.DAYS,
                           unplaced_lines_seen=False, status="complete", baseline=baseline,
                           matched_baseline=baseline, observed=baseline)
        self.save("comparison.json", json.dumps(self.report))
        self.save("comparison.md", wake.metrics.render(self.report))

    @staticmethod
    def stamp(t):
        return datetime.fromtimestamp(t, timezone.utc).strftime("%a %Y-%m-%d %H:%M:%S UTC")

    def save(self, name, text):
        p = self.root / name
        p.write_text(text)
        p.chmod(0o600)
        os.utime(p, (self.now - 5, self.now - 5))

    def test_before_close_and_collecting_do_not_wake(self):
        self.assertIsNone(wake.complete(self.root, wake.END - 1, load))
        self.save("comparison.json", '{"status":"collecting"}')
        self.assertIsNone(wake.complete(self.root, self.now, load))

    def test_exact_pair_and_invocation(self):
        digest = wake.complete(self.root, self.now, load)
        self.assertEqual(len(digest), 64)
        self.assertEqual(wake.verify_service(self.service, self.root, self.now),
                         self.service["InvocationID"])
        msg = wake.prompt(str(uuid.uuid4()), self.root, digest)
        self.assertLess(len(msg.encode()), 1000)
        self.assertIn(digest, msg)

    def test_wrong_days_and_inconsistent_totals(self):
        self.save("comparison.json", json.dumps(dict(self.report, observed_dates=wake.BASE)))
        with self.assertRaisesRegex(ValueError, "wrong_window"):
            wake.complete(self.root, self.now, load)
        self.save("comparison.json", json.dumps(self.report))
        row = self.records[wake.DAYS[0]]
        row["ordinary"]["requests"] += 1
        self.save(row["day"] + ".json", json.dumps(row))
        with self.assertRaisesRegex(ValueError, "daily_totals_mismatch"):
            wake.complete(self.root, self.now, load)

    def test_partial_and_missing_files(self):
        self.save("comparison.md", "older")
        with self.assertRaisesRegex(ValueError, "report_pair_mismatch"):
            wake.complete(self.root, self.now, load)
        (self.root / (wake.DAYS[-1] + ".json")).unlink()
        with self.assertRaises(FileNotFoundError):
            wake.complete(self.root, self.now, load)

    def test_stale_failed_running_and_later_write(self):
        for change in (dict(ActiveState="activating"), dict(Result="failed"),
                       dict(ExecMainStatus="1"), dict(ExecMainStartTimestamp=self.stamp(wake.END - 1)),
                       dict(ExecMainExitTimestamp=self.stamp(self.now - 10))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                wake.verify_service({**self.service, **change}, self.root, self.now)
