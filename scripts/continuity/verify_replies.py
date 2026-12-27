"""Read-only checks for an unchanged native transcript and two new ordinary replies."""

import hashlib
import json
from dataclasses import dataclass


@dataclass(frozen=True)
class History:
    thread: str
    length: int
    digest: bytes


def checkpoint(path, thread, length=None):
    """Keep the original transcript in place. Store only an in-memory checksum."""
    with path.open("rb") as stream:
        head = json.loads(stream.readline())
        if head["type"] != "session_meta" or head["payload"]["id"] != thread:
            raise ValueError("Unexpected native thread")
        if length is None:
            length = stream.seek(0, 2)
        if length < 1:
            raise ValueError("Invalid history length")
        stream.seek(0)
        remaining = length
        digest = hashlib.sha256()
        while remaining:
            chunk = stream.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise ValueError("Transcript was truncated")
            remaining -= len(chunk)
            digest.update(chunk)
        return History(thread, length, digest.digest())


def verify_replies(path, before, prompts, suffix=""):
    """Require two exact inputs and two tool-free completions after a saved checkpoint.

    The caller must separately review answer quality and Vibe's execution receipts.
    Neither conversation text nor credentials are returned.
    """
    if len(prompts) != 2 or prompts[0] == prompts[1] or any(
        not p.strip() or p.lstrip().startswith(("/", "Context recovery:")) for p in prompts
    ):
        raise ValueError("Expected two different ordinary questions")
    if checkpoint(path, before.thread, before.length) != before:
        raise ValueError("Original transcript changed")
    completed = []
    turn = None
    asked = False
    with path.open("rb") as stream:
        stream.seek(before.length)
        for line in stream:
            event = json.loads(line)
            data = event["payload"]
            kind = data.get("type")
            if event["type"] == "response_item" and kind in {"message", "reasoning"}:
                continue
            if event["type"] in {"turn_context", "world_state", "token_usage_record"}:
                continue
            if event["type"] != "event_msg":
                raise ValueError("Unexpected native activity")
            if kind == "thread_settings_applied":
                if data["thread_id"] != before.thread:
                    raise ValueError("Thread changed")
            elif kind == "task_started":
                if turn or len(completed) >= 2 or not data.get("turn_id") or data["turn_id"] in completed:
                    raise ValueError("Unexpected extra or duplicate turn")
                turn = data["turn_id"]
                asked = False
            elif kind == "user_message":
                if not turn or asked or data["message"] != prompts[len(completed)] + suffix:
                    raise ValueError("Unexpected or replayed input")
                asked = True
            elif kind == "task_complete":
                if not turn or not asked or data["turn_id"] != turn or data.get("error"):
                    raise ValueError("Failed or unrelated turn")
                if not (data.get("last_agent_message") or "").strip():
                    raise ValueError("No final reply")
                completed.append(turn)
                turn = None
            elif kind not in {"agent_message", "agent_reasoning", "token_count"}:
                raise ValueError("Tool activity or unrecognized event")
    if len(completed) != 2 or turn:
        raise ValueError("Two ordinary replies have not completed")
    return tuple(completed)
