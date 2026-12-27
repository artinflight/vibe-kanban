#!/usr/bin/env python3
"""Preview a saved text log without changing the source, command or exit status."""
import argparse
from collections import deque
import hashlib
import os
import re
import stat

# Keep the original file available for evidence outside the preview. These are
# navigation hints, never a claim that a run succeeded or every problem was found.
DIAGNOSTIC = re.compile(
    r"\b(?:errors?|failed|failures?|fatal|panic(?:ked)?|exception|traceback|"
    r"denied|refused|blocked|timeout|timed out|aborted|cancelled|warnings?)\b", re.I
)
WIDTH = 360
CHUNK = 65536


def preview(stream, since=None, pattern=DIAGNOSTIC):
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Use a regular text file")
    size = info.st_size
    # Check every previously consumed byte, including edits far from the tail.
    # Hashing in bounded chunks avoids trusting timestamps or retaining log text.
    digest = hashlib.sha256()
    line_no = 0
    if since:
        if not re.fullmatch(r"[0-9]{1,20}:[a-f0-9]{64}", since):
            raise ValueError("Invalid cursor")
        offset, signature = since.split(":")
        remaining = int(offset)
        data = b"\n"
        if remaining > size:
            raise ValueError("File shortened. Inspect again without --since")
        while remaining:
            data = stream.read(min(CHUNK, remaining))
            if not data:
                raise ValueError("File changed during read")
            digest.update(data)
            line_no += data.count(b"\n")
            remaining -= len(data)
        if digest.hexdigest() != signature or not data.endswith(b"\n"):
            raise ValueError("Previous bytes changed. Inspect again without --since")

    start = line_no
    head, first = [], []
    tail, last = deque(maxlen=7), deque(maxlen=4)
    matched = clipped = 0
    # A partial last line is previewed but is not consumed by the cursor.
    # This keeps diagnostics split across writes visible on the next read.
    cursor = f"{stream.tell()}:{digest.hexdigest()}"
    partial = False
    while stream.tell() < size:
        line_no += 1
        display = b""
        hit = False
        length = 0
        rolling = b""
        while stream.tell() < size:
            data = stream.readline(min(CHUNK, size - stream.tell()))
            if not data:
                raise ValueError("File changed during read")
            if b"\0" in data:
                raise ValueError("Binary content. Choose a text log")
            digest.update(data)
            length += len(data)
            display += data[:WIDTH + 1 - len(display)]
            hit = hit or bool(pattern.search((rolling + data).decode("utf-8", "replace")))
            rolling = data[-64:]
            if data.endswith(b"\n"):
                cursor = f"{stream.tell()}:{digest.hexdigest()}"
                break
        partial = not data.endswith(b"\n")
        shortened = length - int(not partial) > WIDTH
        clipped += shortened
        text = display[:WIDTH].decode("utf-8", "replace").rstrip("\r\n")
        item = (line_no, text + (" … [clipped]" if shortened else ""))
        if len(head) < 2:
            head.append(item)
        tail.append(item)
        if hit:
            matched += 1
            if len(first) < 4:
                first.append(item)
            last.append(item)

    final = os.fstat(stream.fileno())
    if final.st_size < size or (final.st_size == size and final.st_mtime_ns != info.st_mtime_ns):
        raise ValueError("File changed during read. Recheck the source")
    rows = sorted(set(head + first + list(last) + list(tail)))
    count = line_no - start
    summary = (f"Preview of {count} lines through byte {size}, {matched} pattern hits, "
               f"{count - len(rows)} lines omitted, {clipped} over {WIDTH} bytes.")
    if partial:
        summary += " Unfinished final line will be revisited."
    if final.st_size > size:
        summary += " File grew. Read again with the cursor."
    return "\n".join([summary, *(f"{n} | {s}" for n, s in rows),
                      "Inspect original line ranges for details. Exit status is separate.",
                      f"--since {cursor}"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file")
    parser.add_argument("--since", help="Cursor from the last preview of this log")
    parser.add_argument("--match", help="Additional case-insensitive literal text")
    args = parser.parse_args()
    try:
        pattern = DIAGNOSTIC
        if args.match:
            pattern = re.compile(f"(?:{DIAGNOSTIC.pattern})|{re.escape(args.match)}", re.I)
        fd = os.open(args.file, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
        with os.fdopen(fd, "rb") as stream:
            print(preview(stream, args.since, pattern))
    except (OSError, ValueError, re.error) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
