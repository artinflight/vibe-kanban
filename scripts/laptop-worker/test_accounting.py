import datetime as dt
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import uuid

import accounting
import admission

CU = Path("/mnt/vk-storage/cu-credit-aware/goal-list-release-20261006-d47ja5tl/cu/src")


def uid():
    return str(uuid.uuid4())


def tokens(n):
    return dict(inputTokens=12*n, cachedInputTokens=3*n, outputTokens=5*n,
                reasoningOutputTokens=2*n, totalTokens=17*n)


class UsageTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path.cwd().resolve())
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.job = dict(session=uid(), workspace=uid(), model="gpt-5.4", effort="high")
        self.thread = uid()
        self.start()

    def new(self):
        return accounting.Usage(dict(self.job, execution=uid()), self.root)

    def start(self):
        self.turn = uid()
        self.usage = self.new()
        self.usage.before_send(dict(method="turn/start", params=dict(
            threadId=self.thread, input="must never persist")))
        self.event("turn/started", turn=dict(id=self.turn))

    def event(self, method, **params):
        self.usage.receive(dict(method=method, params=dict(threadId=self.thread, **params)))

    def update(self, n):
        self.event("thread/tokenUsage/updated", turnId=self.turn,
                   tokenUsage={"total": tokens(n), "last": tokens(1)})

    def finish(self):
        self.event("turn/completed", turn=dict(id=self.turn, status="completed"))

    def row(self):
        return dict(id=next(iter(self.usage.events)), nativeThreadId=self.thread,
                    nativeTurnId=self.turn, model=self.job["model"], serviceTier="standard",
                    reasoningEffort="high", **tokens(1))

    def test_exclusive_host_lane_and_unsettled_fence(self):
        with self.assertRaises(ValueError), accounting.pilot_lane(self.root):
            self.fail("unsettled execution should block admission")
        directory = self.root / "separate"
        with accounting.pilot_lane(directory):
            with self.assertRaises(BlockingIOError), accounting.pilot_lane(directory):
                self.fail("second lane admitted")
        with accounting.pilot_lane(directory):
            self.assertRaises(sqlite3.OperationalError, accounting.check_store, directory / "absent")
            self.assertFalse((directory / "absent").exists())

    def test_missing_usage_and_disconnect_fence_next_execution(self):
        self.assertRaises(ValueError, self.new)
        self.finish()
        self.assertRaises(ValueError, self.usage.export)
        self.assertRaises(ValueError, self.new)

    def test_readback_must_match_exactly(self):
        self.update(1)
        self.finish()
        self.usage.export()
        row = self.row()
        for observations in [[], [row, row], [dict(row, model="other")],
                             [dict(row, nativeTurnId=uid())], [dict(row, **tokens(2))]]:
            self.assertRaises(ValueError, self.usage.confirm, observations)
            self.assertRaises(ValueError, self.new)

    def test_gap_and_invalid_counters(self):
        self.assertRaises(ValueError, self.update, 2)
        for bad in (True, -1, 0.5, 13):
            self.assertRaises(ValueError, accounting.counters, dict(tokens(1), cachedInputTokens=bad))
        self.assertRaises(ValueError, self.new)

    def test_resume_replay_and_privacy(self):
        self.update(1)
        self.update(1)
        self.finish()
        self.usage.export()
        self.usage.confirm([self.row()])
        self.start()
        self.assertRaises(ValueError, self.update, 1)
        self.update(2)
        self.finish()
        self.usage.export()
        self.usage.confirm([self.row()])
        for path in self.root.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"must never persist", path.read_bytes())

    @unittest.skipUnless(CU.exists() and os.path.ismount("/mnt/vk-storage")
                         and Path.cwd().resolve().is_relative_to("/mnt/vk-storage"),
                         "requires the MCP CU source and mounted SSD")
    def test_cu_scan_twice_and_resume(self):
        # Use the deployed CU code with a disposable SSD DB. No live service calls.
        db = self.root / "test.sqlite"
        for start, end in [(1, 2), (3, 3)]:
            if start > 1:
                self.start()
            for i in range(start, end + 1):
                self.update(i)
                self.update(i)
            self.finish()
            source = self.usage.export()
            subprocess.run(["node", "--input-type=module", "-e", """
                import {scanUsage} from './usage-scanner.js';
                import {RoutingStore} from './routing-store.js';
                const [root, db] = process.argv.slice(1);
                const store = new RoutingStore(db);
                for (let i = 0; i < 2; ++i) {
                    const scan = await scanUsage({roots:[root], hours:1, nowMs:Date.now()+1000,
                        includeObservations:true, appUsageFile:'', vibeDbPath:db+'.absent'});
                    store.ingestScan(scan);
                }
                store.db.close();
            """, source, db], cwd=CU, check=True, timeout=15)
            rows = list(accounting.read_cu(self.usage.events, db))
            self.assertEqual(len(rows), end-start+1)
            self.usage.confirm(rows)
        conn = sqlite3.connect(db.as_uri()+"?mode=ro", uri=True)
        self.addCleanup(conn.close)
        observations = [json.loads(row[0]) for row in conn.execute("SELECT body FROM observations")]
        self.assertEqual(len(observations), 3)
        self.assertEqual(sum(o["totalTokens"] for o in observations), 51)


class AdmissionTest(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime.now(dt.timezone.utc)
        stamp = dict(observedAt=self.now.isoformat(), fresh=True,
                     expiresAt=(self.now+dt.timedelta(seconds=3)).isoformat())
        weekly = dict(usedPercent=50, windowMinutes=10080,
                      resetsAt=(self.now+dt.timedelta(days=3)).isoformat())
        self.mobile = dict(weekly=weekly, fresh=True, checkedAt=self.now.isoformat(),
                           shortWindowStatus="not_reported")
        self.capacity = dict(**stamp, enabled=True, canRun=True, authoritative=True,
                             weeklyUsedPercent=50, creditBudget={"hold": None})
        self.credits = dict(**stamp, contractVersion="account-credit-budget-v1",
                            scope="all-account-use", unit="credit",
                            weeklyCredits=dict(**stamp, unit="credit", overnight=None,
                                               contractVersion="weekly-credit-allocation-v1"),
                            normalAllowance=dict(fresh=True, weekly=weekly, shortWindowStatus="not_reported"),
                            admission=dict(stopLaunchingMoreTurns=False))

    def state(self):
        return admission.assess(self.mobile, self.capacity, self.credits, self.now, 20)

    def test_missing_authority_never_uses_an_older_observation(self):
        for weekly, capacity, reason in (
            (None, self.capacity, "weekly_observation_unknown"),
            (self.mobile["weekly"], None, "capacity_not_authoritative"),
        ):
            with (patch.object(admission, "get", side_effect=[
                    dict(self.mobile, weekly=weekly), {"capacity": capacity}, self.credits]),
                  patch.object(admission.ordinary, "reserve", return_value=20),
                  patch.object(admission.allowance, "latest") as latest):
                report = admission.readback()
                self.assertIn(reason, report["holds"])
                self.assertFalse(report["laptop_matched"])
                self.assertEqual(report["budget_ttl_s"], 0)
                latest.assert_not_called()

    def test_separate_readbacks(self):
        self.assertFalse(self.state()["holds"])
        self.assertEqual(self.state()["budget_ttl_s"], 5)
        self.credits["admission"]["stopLaunchingMoreTurns"] = None
        self.capacity.update(enabled=False, canRun=False)
        self.assertFalse(self.state()["holds"])
        self.assertFalse(self.state()["scheduled_enabled"])
        self.assertEqual(self.state()["weekly_remaining_percent"], 50)
        self.mobile["weekly"]["usedPercent"] = 97
        self.assertIn("weekly_pause", self.state()["holds"])
        self.now += dt.timedelta(seconds=60)
        self.assertIsNone(self.state()["weekly_remaining_percent"])

    def test_credit_and_background_status_are_separate(self):
        self.capacity.update(canRun=False, enabled=False, creditBudget={"hold": "Review past excess"})
        self.credits.update(fresh=False, expiresAt=None, admission={"stopLaunchingMoreTurns": None})
        self.credits["weeklyCredits"]["fresh"] = False
        state = self.state()
        self.assertFalse(state["holds"])
        self.assertFalse(state["scheduled_can_run"])
        self.assertEqual(state["credit_hold"], "Review past excess")
        self.credits["normalAllowance"]["fresh"] = False
        self.assertTrue(self.state()["holds"])

    def test_protected_reserve_and_overnight_stop(self):
        self.mobile["weekly"]["usedPercent"] = self.capacity["weeklyUsedPercent"] = 80
        self.assertIn("protected_reserve", self.state()["holds"])
        self.mobile["weekly"]["usedPercent"] = self.capacity["weeklyUsedPercent"] = 79
        self.assertFalse(self.state()["holds"])
        night = dict(contractVersion="overnight-credit-checkpoint-v1", stopLaunchingMoreTurns=False,
                     fresh=True, observedAt=self.now.isoformat(),
                     expiresAt=(self.now+dt.timedelta(seconds=2)).isoformat())
        self.credits["weeklyCredits"]["overnight"] = night
        self.assertEqual(self.state()["budget_ttl_s"], 2)
        self.credits["admission"]["stopLaunchingMoreTurns"] = None
        self.assertTrue(self.state()["holds"])
        self.credits["admission"]["stopLaunchingMoreTurns"] = False
        night["stopLaunchingMoreTurns"] = True
        self.assertTrue(self.state()["holds"])
        night.update(stopLaunchingMoreTurns=False, fresh=False)
        self.assertTrue(self.state()["holds"])

    def test_short_window_and_expiry(self):
        self.mobile["shortWindowStatus"] = None
        self.assertIn("short_window_unknown", self.state()["holds"])
        self.mobile["shortWindow"] = dict(usedPercent=90,
            resetsAt=(self.now+dt.timedelta(minutes=4)).isoformat())
        self.assertIn("short_window_unavailable", self.state()["holds"])
        self.assertIn("allowance_disagreement", self.state()["holds"])
        self.capacity["observedAt"] = (self.now-dt.timedelta(seconds=59)).isoformat()
        self.assertEqual(self.state()["budget_ttl_s"], 1)

    def test_laptop_queue_refusal_is_exact_and_temporary(self):
        note = "laptop: FFmpeg or input unavailable to Laptop worker"
        job = dict(host=None, state="queued", app="ffmpeg", note=note, receipt=None, started=None)
        desktop = dict(host="desktop", state="running", app="ffmpeg")
        state = admission.production_demand([desktop, job], True)
        self.assertEqual(state["unavailable_ffmpeg"], 1)
        self.assertFalse(admission.production_busy(state))
        self.assertTrue(admission.production_busy(admission.production_demand([job], False)))
        for change in (dict(note=None), dict(note="validating inputs on laptop"),
                       dict(note="laptop: connection failed"), dict(note=note + "; other"),
                       dict(host="laptop"), dict(receipt={"phase": "assigned"}),
                       dict(started=self.now.isoformat())):
            state = admission.production_demand([job, {**job, **change}], True)
            self.assertTrue(admission.production_busy(state))
        for missing in ("started", "receipt"):
            incomplete = {key: val for key, val in job.items() if key != missing}
            self.assertTrue(admission.production_busy(admission.production_demand([incomplete], True)))
        held = dict(host="laptop", state="held", app="premiere")
        self.assertTrue(admission.production_busy(admission.production_demand([held, job], True)))
        for change in (dict(host="unknown"), dict(state="running")):
            self.assertRaises(ValueError, admission.production_demand, [{**job, **change}], True)

    def test_new_reservation_during_host_sample_blocks_preflight(self):
        clear = admission.production_demand([], True)
        held = dict(clear, laptop_reserved=True)
        with (patch.object(admission, "queue_status", side_effect=[clear, held]),
              patch.object(admission, "sample_host"),
              patch.object(admission, "resources_clear", return_value=True),
              patch.object(admission.ordinary, "verify") as verify):
            self.assertRaisesRegex(RuntimeError, "demand changed", admission.check, True,
                                   meter=None, job={}, branch="")
            verify.assert_not_called()

    def test_workload_priority(self):
        with patch.object(admission, "queue_status", return_value=dict(
                dispatcher_active=True, laptop_reserved=False, waiting_ffmpeg=1)), patch.object(
                admission, "readback") as read:
            self.assertRaises(RuntimeError, admission.check, True, meter=None, job={}, branch="")
            read.assert_not_called()
        sample = dict(cpu_percent=[10]*4, free_gib=40, worker_busy=False,
                      available_mib=5000, production_processes=0)
        self.assertTrue(admission.resources_clear(sample))
        for diff in [dict(worker_busy=True), dict(cpu_percent=[95]*4),
                     dict(production_processes=1), dict(available_mib=3800)]:
            self.assertFalse(admission.resources_clear({**sample, **diff}))
