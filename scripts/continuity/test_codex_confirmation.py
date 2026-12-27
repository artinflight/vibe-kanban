import io
import json
import unittest

from codex_confirmation import compare, read_notice


def notice(message="private", retry=False):
    return {"method": "error", "params": {
        "threadId": "thread", "turnId": "turn", "willRetry": retry,
        "error": {
            "codexErrorInfo": "misalignmentPolicyViolation",
            "misalignment": {
                "detailedExplanation": "private explanation",
                "steer": {"message": message},
            },
        },
    }}


def capture(*events):
    raw = "\n".join(map(json.dumps, events))
    return io.StringIO("".join(
        json.dumps({"Stdout": raw[i:i + 7]}) + "\n" for i in range(0, len(raw), 7)
    ))


def rollout():
    header = {"type": "session_meta", "payload": {"id": "thread"}}
    history = [
        {"type": "user_message", "message": "private"},
        {"type": "task_complete", "turn_id": "turn",
         "error": {"codex_error_info": "misalignment_policy_violation"}},
        {"type": "task_started", "turn_id": "next"},
        {"type": "agent_message", "message": "private"},
        {"type": "user_message", "message": "private\nnotes"},
        {"type": "task_complete", "turn_id": "next"},
        {"type": "task_started", "turn_id": "later"},
        {"type": "user_message", "message": "private"},
    ]
    rows = [header] + [{"type": "event_msg", "payload": p} for p in history]
    return io.StringIO("\n".join(map(json.dumps, rows)))


class ConfirmationTest(unittest.TestCase):
    def test_fragmented_notice_and_non_disclosure(self):
        instruction = read_notice(capture(notice()), "thread", "turn")
        report = compare(rollout(), "thread", "turn", instruction)
        self.assertEqual(report["subsequent_matches"], [
            {"standalone": False, "extra_characters": 6},
            {"standalone": True, "extra_characters": 0},
        ])
        self.assertNotIn("private", json.dumps(report))

    def test_unrelated_or_ambiguous_notices_fail_closed(self):
        for events in [
            [{"result": notice()}],
            [notice(retry=True)],
            [notice(message=" ")],
            [notice(), notice(message="different")],
        ]:
            with self.assertRaises(ValueError):
                read_notice(capture(*events), "thread", "turn")

    def test_wrong_binding(self):
        for thread, turn in [("wrong", "turn"), ("thread", "other")]:
            with self.assertRaises(ValueError):
                read_notice(capture(notice()), thread, turn)
            with self.assertRaises(ValueError):
                compare(rollout(), thread, turn, "private")


class ProfileTest(unittest.TestCase):
    def setUp(self):
        self.name = "CONTINUATION_READ_ONLY_EXAMPLE"
        self.profiles = {"executors": {"CODEX": {
            "DEFAULT": {"CODEX": {"append_prompt": "shared notices"}},
            "RECOMMEND_READ_ONLY": {"CODEX": {
                "sandbox": "read-only", "append_prompt": "shared notices",
                "model": "same", "model_reasoning_effort": "high",
            }},
        }}}

    def test_preserve_settings_and_separate_notes(self):
        from confirmation_profile import stage, unstage
        result = stage(self.profiles, self.name)
        expected = result["executors"]["CODEX"][self.name]
        self.assertNotIn(self.name, self.profiles["executors"]["CODEX"])
        profile = expected["CODEX"]
        self.assertEqual(profile["sandbox"], "read-only")
        self.assertEqual(profile["model"], "same")
        self.assertEqual(profile["model_reasoning_effort"], "high")
        self.assertIsNone(profile["append_prompt"])
        self.assertIn("shared notices", profile["developer_instructions"])
        self.assertEqual(unstage(result, self.name, expected), self.profiles)
        result["executors"]["CODEX"]["NEW"] = {}
        self.assertIn("NEW", unstage(result, self.name, expected)["executors"]["CODEX"])

    def test_conflicting_changes_and_unsafe_base(self):
        from confirmation_profile import stage, unstage
        result = stage(self.profiles, self.name)
        with self.assertRaises(ValueError):
            stage(result, self.name)
        with self.assertRaises(ValueError):
            unstage(result, self.name, {"CODEX": {}})
        self.profiles["executors"]["CODEX"]["RECOMMEND_READ_ONLY"]["CODEX"]["sandbox"] = "workspace-write"
        with self.assertRaises(ValueError):
            stage(self.profiles, self.name)

    def test_stable_profile_names(self):
        from confirmation_profile import stage, unstage
        for suffix in ("8DCA", "EXAMPLE7", "_EXAMPLE", ""):
            with self.assertRaises(ValueError):
                stage(self.profiles, "CONTINUATION_READ_ONLY_" + suffix)
        name = "CONTINUATION_READ_ONLY_8_DCA"
        result = stage(self.profiles, name)
        expected = result["executors"]["CODEX"][name]
        self.assertEqual(unstage(result, name, expected), self.profiles)
        with self.assertRaises(ValueError):
            unstage(self.profiles, name, None)
