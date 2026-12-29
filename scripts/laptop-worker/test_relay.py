"""Exercise both directions of the host relay without contacting any service."""
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import uuid

import accounting
import bridge


class RelayTest(unittest.TestCase):
    def test_wrong_account_never_sends_prompt(self):
        meter = Mock()
        meter.verify.side_effect = ValueError("mismatch")
        usage = Mock(started=False)
        command = [sys.executable, "-I", "-c", """
import json, sys
assert json.loads(sys.stdin.readline()) == {"vkHeartbeat": True}
request = json.loads(sys.stdin.readline())
assert request["method"] == "account/rateLimits/read"
print(json.dumps({"id":request["id"], "result":{"accountId":"wrong"}}), flush=True)
sys.stdin.readline()
"""]
        read, write = os.pipe()
        with (os.fdopen(read, "rb") as source, os.fdopen(write, "wb") as writer,
              patch("bridge.send", wraps=bridge.send) as sent):
            writer.write(b'{"id":7,"method":"turn/start","params":{"input":"local only"}}\n')
            writer.flush()
            with self.assertRaisesRegex(ValueError, "mismatch"):
                bridge.supervise(command, cwd="/", source=source, env={}, usage=usage,
                                 verify=Mock(), meter=meter, check=lambda: time.monotonic()+5)
            usage.before_send.assert_not_called()
            self.assertEqual([call.args[1].get("method") for call in sent.call_args_list],
                             [None, "account/rateLimits/read"])

    def test_lost_cu_ack_keeps_native_answer_and_closes_admission(self):
        def uid():
            return str(uuid.uuid4())

        thread, turn = uid(), uid()
        job = dict(session=uid(), execution=uid(), workspace=uid(), model="chosen", effort="low")
        usage = dict(inputTokens=3, cachedInputTokens=1, outputTokens=2,
                     reasoningOutputTokens=0, totalTokens=5)

        def frame(method, **params):
            return dict(method=method, params=dict(threadId=thread, **params))

        events = [
            frame("turn/started", turn=dict(id=turn, status="inProgress")),
            frame("thread/tokenUsage/updated", turnId=turn, tokenUsage=dict(total=usage, last=usage)),
            frame("turn/completed", turn=dict(id=turn, status="completed")),
        ]
        command = [sys.executable, "-I", "-c", """
import json, sys
assert json.loads(sys.stdin.readline()) == {"vkHeartbeat": True}
request = json.loads(sys.stdin.readline())
assert request["method"] == "account/rateLimits/read"
print(json.dumps({"id":request["id"], "result":{"accountId":"private"}}), flush=True)
assert json.loads(sys.stdin.readline())["method"] == "turn/start"
for row in json.loads(sys.argv[1]):
    print(json.dumps(row), flush=True)
""", json.dumps(events)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            receipt = accounting.Usage(job, root)
            read, write = os.pipe()
            out = io.BytesIO()
            with (os.fdopen(read, "rb") as source, os.fdopen(write, "wb") as writer,
                  patch("sys.stdout", new=type("Output", (), {"buffer": out})),
                  patch("sys.stderr", new=io.StringIO()) as error,
                  patch("accounting.request_scan") as scan,
                  patch("accounting.read_cu", side_effect=sqlite3.OperationalError("private")),
                  patch.object(bridge, "snapshot") as verify):
                meter = Mock()
                bridge.send(writer, frame("turn/start"))
                bridge.supervise(command, cwd=root, source=source, env={}, usage=receipt,
                                 verify=verify, meter=meter, check=lambda: time.monotonic()+5)
                meter.verify.assert_called_once_with({"accountId": "private"})
                verify.assert_called_once_with()
                scan.assert_called_once_with(receipt.path)
                self.assertEqual(error.getvalue(), "Laptop usage unconfirmed, admission held\n")
            self.assertEqual([json.loads(row) for row in out.getvalue().splitlines()], events)
            self.assertTrue(receipt.pending.is_file())
            self.assertFalse((receipt.path / "ack.json").exists())
            self.assertRaises(ValueError, accounting.Usage, dict(job, execution=uid()), root)
