#!/usr/bin/env python3
"""Compare a Vibe continuation notice with subsequent native inputs, without printing them."""

import argparse
import json
from pathlib import Path


def notifications(capture):
    # Stdout chunks may span several records or contain a large thread/read response.
    fragments = []
    for record in capture:
        chunk = json.loads(record).get("Stdout")
        if not isinstance(chunk, str):
            continue
        for piece in chunk.splitlines(keepends=True):
            fragments.append(piece)
            if piece.endswith("\n"):
                yield "".join(fragments)
                fragments.clear()
    if fragments:
        yield "".join(fragments)


def read_notice(capture, thread, turn):
    """Accept only a terminal error for the requested thread and turn."""
    instruction = None
    for line in notifications(capture):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("method") != "error":
            continue
        data = event["params"]
        if (data.get("threadId"), data.get("turnId")) != (thread, turn):
            continue
        if data.get("willRetry") is not False:
            continue
        error = data["error"]
        if error.get("codexErrorInfo") != "misalignmentPolicyViolation":
            continue
        details = error["misalignment"]
        explanation = details["detailedExplanation"]
        message = details["steer"]["message"]
        if not all(isinstance(v, str) and v.strip() for v in (explanation, message)):
            raise ValueError("Incomplete notice")
        if instruction is not None and message != instruction:
            raise ValueError("Conflicting instructions")
        instruction = message
    if instruction is None:
        raise ValueError("No matching notice")
    return instruction


def compare(rollout, thread, turn, instruction):
    """Only count user messages from later turns in the same native thread."""
    header = json.loads(next(rollout))
    if header.get("type") != "session_meta" or header["payload"]["id"] != thread:
        raise ValueError("Wrong native thread")
    blocked = False
    matches = []
    active = False
    for line in rollout:
        event = json.loads(line)
        if event.get("type") != "event_msg":
            continue
        data = event["payload"]
        kind = data.get("type")
        if kind == "task_complete":
            active = False
            if data.get("turn_id") == turn:
                if (data.get("error") or {}).get("codex_error_info") != "misalignment_policy_violation":
                    raise ValueError("Wrong failure type")
                blocked = True
        elif blocked and kind == "task_started":
            active = True
        elif active and kind == "user_message":
            message = data["message"]
            if instruction in message:
                matches.append({
                    "standalone": message == instruction,
                    "extra_characters": len(message) - len(instruction),
                })
    if not blocked:
        raise ValueError("No matching failed turn")
    return {"instruction_characters": len(instruction), "subsequent_matches": matches}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("rollout", type=Path)
    parser.add_argument("thread")
    parser.add_argument("turn")
    args = parser.parse_args()
    try:
        with args.capture.open(encoding="utf-8") as capture:
            instruction = read_notice(capture, args.thread, args.turn)
        with args.rollout.open(encoding="utf-8") as rollout:
            print(json.dumps(compare(rollout, args.thread, args.turn, instruction)))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, StopIteration):
        parser.error("Unable to verify the selected thread and terminal continuation notice")
