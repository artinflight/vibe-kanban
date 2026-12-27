import json
import tempfile
import unittest
from pathlib import Path

from verify_replies import checkpoint, verify_replies


def record(kind, **data):
    return {"type": "event_msg", "payload": {"type": kind, **data}}


def turn(key, question):
    return [
        record("task_started", turn_id=key),
        record("user_message", message=question + "\nshared"),
        record("agent_message", message="answer"),
        record("task_complete", turn_id=key, last_agent_message="answer"),
    ]


class ReplyTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "rollout"
        self.write([{"type": "session_meta", "payload": {"id": "original"}}])
        self.before = checkpoint(self.path, "original")
        self.prompts = ["Question one?", "Question two?"]
        self.rows = turn("a", self.prompts[0]) + turn("b", self.prompts[1])

    def write(self, rows):
        with self.path.open("a") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")

    def verify(self):
        return verify_replies(self.path, self.before, self.prompts, "\nshared")

    def test_two_ordinary_turns(self):
        self.rows.insert(1, {"type": "world_state", "payload": {}})
        self.rows.insert(3, {"type": "token_usage_record", "payload": {}})
        self.write(self.rows)
        self.assertEqual(self.verify(), ("a", "b"))

    def test_status_and_one_ack_are_insufficient(self):
        with self.assertRaises(ValueError):
            self.verify()
        self.write(self.rows[:4])
        with self.assertRaises(ValueError):
            self.verify()

    def test_rejection_in_second_turn(self):
        self.rows[-1]["payload"]["error"] = {"message": "blocked"}
        self.write(self.rows)
        with self.assertRaises(ValueError):
            self.verify()

    def test_unexpected_input(self):
        self.rows[1]["payload"]["message"] = "Context recovery: replay"
        self.write(self.rows)
        with self.assertRaises(ValueError):
            self.verify()

    def test_tools_detected(self):
        self.rows.insert(2, {"type": "response_item", "payload": {"type": "function_call"}})
        self.write(self.rows)
        with self.assertRaises(ValueError):
            self.verify()

    def test_earlier_history_changed(self):
        self.write(self.rows)
        self.path.write_bytes(self.path.read_bytes().replace(b"original", b"replaced"))
        with self.assertRaises(ValueError):
            self.verify()
