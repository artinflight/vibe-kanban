from collections import Counter
from datetime import date
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import codex_context_metrics as metrics


def usage(key="never-persist-this-id"):
    return {"type": "token_usage_record", "payload": {
        "response_id": key, "usage": {"input_tokens": 120, "cached_input_tokens": 95,
                                      "output_tokens": 30, "total_tokens": 150},
    }}


def point(t, used=10, reset=22, account="account", credit="10.0"):
    return (t, account, json.dumps({"weekly": {"usedPercent": used, "resetsAt": reset},
                                    "balance": credit}))


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.start = date.fromisoformat("2026-12-12")
        self.end = date.fromisoformat("2026-12-20")
        self.item = {"type": "session_meta", "payload": {"source": "vscode"}}

    def test_account_interval_coverage(self):
        stats = metrics.account([point(0, 0), point(30000, 2, credit="9.50"),
                                 point(31000, 1), point(35000, 40, 23),
                                 point(400000, 70, 23), point(430000, 72, 23, credit=None)])
        self.assertEqual(stats["weekly_points"], 4)
        self.assertEqual(stats["credit_down"], 0.5)
        self.assertEqual(stats["gaps"], 1)
        self.assertEqual(stats["cycle_breaks"], 1)
        self.assertEqual(stats["invalid"], 1)
        self.assertEqual(stats["covered_ms"], 60000)
        self.assertEqual(stats["credit_ms"], 30000)
        with self.assertRaises(ValueError):
            metrics.account([point(0), point(30000, account="different")])

    def test_response_id_dedup_and_cache_accounting(self):
        c, seen = Counter(), set()
        for _ in range(2):
            metrics.measure(usage(), c, seen, len)
        self.assertEqual((c["requests"], c["duplicate_usage"], c["uncached"]), (1, 1, 25))
        bad = usage("invalid")
        bad["payload"]["usage"]["cached_input_tokens"] = 200
        with self.assertRaises(ValueError):
            metrics.measure(bad, c, seen, len)

    def test_midnight_roles_and_compaction(self):
        stream = self.path / "rollout-old.jsonl"
        self.item["payload"]["source"] = {"subagent": {"other": "guardian"}}
        rows = [self.item, {"timestamp": "2026-12-11T23:59:59Z", **usage("outside")}]
        for item in (usage(), {"type": "compacted", "payload": {}},
                     {"type": "response_item", "payload": {"type": "custom_tool_call_output",
                      "output": [{"text": "a" * 4100}, {"image_url": "private"}]}}):
            rows.append({"timestamp": "2026-12-12T00:00:00Z", **item})
        stream.write_text("\n".join(map(json.dumps, rows)) + "\ninvalid undated\n")
        stamp = metrics.midnight(self.start + metrics.DAY)
        os.utime(stream, (stamp, stamp))
        result, skipped = metrics.collect(self.path, [self.start], len)
        self.assertEqual(skipped, 1)
        day = result[str(self.start)]
        self.assertEqual(day["ordinary"]["requests"], 0)
        self.assertEqual(day["review"]["requests"], 1)
        self.assertEqual(day["review"]["compactions"], 1)
        self.assertEqual(day["review"]["large_text"], 4100)
        with stream.open("a") as f:
            f.write('{"timestamp":"2026-12-12T10:00:00Z",broken}\n')
        os.utime(stream, (stamp, stamp))
        with self.assertRaisesRegex(ValueError, "Unreadable record"):
            metrics.collect(self.path, [self.start], len)

    def test_match_weekdays(self):
        def row(n):
            return {"ordinary": {"requests": n}, "review": {}, "other": {}, "account": {}}

        base = {"2026-12-12": row(9), "2026-12-13": row(4)}
        a, b = metrics.comparable(base, {"2026-12-20": row(3)})
        self.assertEqual((a["ordinary"]["requests"], b["ordinary"]["requests"]), (4, 3))

    def test_closed_day_backfill_and_privacy(self):
        db = self.path / "test.sqlite"
        args = SimpleNamespace(before=self.start, after=self.end, out=self.path,
                               credits=db, sessions=self.path)
        stream = self.path / "rollout-fixture.jsonl"
        with sqlite3.connect(db) as conn, stream.open("w") as f:
            conn.execute("CREATE TABLE credit_snapshots(id INTEGER PRIMARY KEY, at, account_key, body)")
            print(json.dumps(self.item), file=f)
            for n in range(15):
                day = self.start + metrics.DAY * n
                for t in (0, 30000):
                    conn.execute("INSERT INTO credit_snapshots(at,account_key,body) VALUES (?,?,?)",
                                 point(metrics.midnight(day) * 1000 + t, account="secret-account"))
                for item in (usage("id-secret-" + str(n)), {"type": "response_item",
                              "payload": {"role": "user", "content": [{"text": "secret-prompt"}]}}):
                    print(json.dumps({"timestamp": f"{day}T00:00:00Z", **item}), file=f)
        # Fixture rows extend beyond the host clock.
        stamp = metrics.midnight(self.end + 7 * metrics.DAY)
        os.utime(stream, (stamp, stamp))
        tok = SimpleNamespace(get_encoding=lambda _: SimpleNamespace(encode_ordinary=str.encode))
        with patch.dict(sys.modules, {"tiktoken": tok}):
            metrics.run(args, self.end)
            target = self.path / "comparison.json"
            self.assertEqual(json.loads(target.read_text())["status"], "collecting")
            metrics.run(args, self.end + metrics.DAY)
            self.assertEqual(json.loads(target.read_text())["observed_dates"], [str(self.end)])
            metrics.run(args, self.end + 7 * metrics.DAY)
            receipt = target.read_text()
            metrics.run(args, self.end + 20 * metrics.DAY)
            self.assertEqual(target.read_text(), receipt)
            self.assertEqual(json.loads(receipt)["observed"]["ordinary"]["requests"], 7)
            self.assertNotIn("secret", "".join(p.read_text() for p in self.path.glob("*.json")))
            self.assertFalse((self.path / "2026-12-19.json").exists())


if __name__ == "__main__":
    unittest.main()
