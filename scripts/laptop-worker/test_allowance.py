import datetime as dt
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

import allowance


class AllowanceTest(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        self.week_end = self.now + dt.timedelta(days=2)
        self.meter = allowance.Meter()
        self.row = dict(source="account/rateLimits/read", timestamp=self.now.isoformat(),
                        accountKey=hashlib.sha256(b"test").hexdigest(), poolId="codex",
                        weekly=dict(resetsAt=self.week_end.isoformat(), usedPercent=55, windowMinutes=10080),
                        shortWindow=None, shortWindowStatus="not_reported")
        self.mobile = dict(self.row, checkedAt=self.row["timestamp"], fresh=True)
        self.bucket = dict(limitId="codex", planType="pro", spendControlReached=False, primary=dict(resetsAt=int(self.week_end.timestamp()),
                           usedPercent=55, windowDurationMins=10080), secondary=None)
        self.raw = dict(accountId="test", ordinaryUsageAllowed=True, rateLimits=self.bucket,
                        rateLimitsByLimitId={"codex": self.bucket})

    def observe(self):
        return self.meter.observe(self.row, self.mobile, self.now)

    def test_regular_pool_and_identity(self):
        self.assertEqual(self.observe(), 60)
        self.raw["rateLimitsByLimitId"]["other"] = dict(self.bucket, spendControlReached=True)
        self.meter.verify(self.raw)
        self.assertTrue(self.meter.matched)
        self.assertRaises(ValueError, self.meter.verify, dict(self.raw, accountId="wrong"))
        self.row["accountKey"] = "0"*64
        self.assertRaises(ValueError, self.observe)

    def test_limit_or_disagreement(self):
        self.observe()
        for change in [dict(limitId="other"), dict(spendControlReached=True),
                       dict(rateLimitReachedType="limit"), dict(primary=None),
                       dict(primary=dict(self.bucket["primary"], usedPercent=56))]:
            raw = dict(accountId="test", ordinaryUsageAllowed=True, rateLimits={**self.bucket, **change})
            self.assertRaises((KeyError, ValueError), self.meter.verify, raw)
        self.assertFalse(self.meter.matched)

    def test_included_permission_required_on_active_account(self):
        self.observe()
        for permission in (None, False, 1, "true"):
            self.assertRaises(ValueError, self.meter.verify, dict(self.raw, ordinaryUsageAllowed=permission))
        for change in (dict(planType="unknown"), dict(spendControlReached=None),
                       dict(individualLimit=dict(remainingPercent=0, resetsAt=int(self.week_end.timestamp()))),
                       dict(individualLimit=dict(remainingPercent=10, resetsAt=0))):
            self.assertRaises(ValueError, self.meter.verify,
                              dict(self.raw, rateLimits={**self.bucket, **change}))
        self.assertFalse(self.meter.matched)

    def test_short_window_bound(self):
        end = self.now + dt.timedelta(seconds=20)
        self.bucket["secondary"] = dict(resetsAt=int(end.timestamp()), usedPercent=15, windowDurationMins=300)
        for obj in (self.row, self.mobile):
            obj.update(shortWindow=dict(resetsAt=end.isoformat(), usedPercent=15, windowMinutes=300),
                       shortWindowStatus="reported")
        self.assertEqual(self.observe(), 20)
        self.meter.verify(self.raw)
        self.bucket["secondary"] = None
        self.assertRaises(ValueError, self.meter.verify, self.raw)

    def test_expired_and_inconsistent_readings(self):
        self.mobile["fresh"] = False
        self.assertRaises(ValueError, self.observe)
        self.mobile["fresh"] = True
        self.now += dt.timedelta(seconds=60)
        self.assertRaises(ValueError, self.observe)
        self.now -= dt.timedelta(seconds=60)
        self.mobile["weekly"] = dict(self.row["weekly"], usedPercent=54)
        self.assertRaises(ValueError, self.observe)

    def test_do_not_use_previous_valid_observation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp).resolve() / "fixture.sqlite"
            conn = sqlite3.connect(db)
            try:
                conn.execute("CREATE TABLE allowance (id, timestamp, body)")
                body = json.dumps(self.row)
                conn.execute("INSERT INTO allowance VALUES (?,?,?)",
                             (hashlib.sha256(body.encode()).hexdigest(), self.row["timestamp"], body))
                conn.commit()
                self.assertEqual(allowance.latest(db), self.row)
                conn.execute("INSERT INTO allowance VALUES ('invalid','later','{}')")
                conn.commit()
                self.assertRaises(ValueError, allowance.latest, db)
            finally:
                conn.close()
