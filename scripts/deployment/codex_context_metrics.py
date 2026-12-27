"""Finite UTC observation windows. Persist only counts, never messages or identifiers."""
import argparse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from codex_context import COMMON, DIRECT

DAY = timedelta(days=1)
ROLES = ("ordinary", "review", "other")


def midnight(day):
    return int(datetime.combine(day, datetime.min.time(), timezone.utc).timestamp())


def account(rows):
    """Use adjacent observations within a reset cycle. Reject gaps and mixed accounts."""
    previous = None
    totals = Counter()
    identities = set()
    for at, identity, body in rows:
        identities.add(identity)
        record = json.loads(body)
        weekly = record.get("weekly") or {}
        reset, used = weekly.get("resetsAt"), weekly.get("usedPercent")
        try:
            balance = Decimal(str(record.get("balance")))
            if not balance.is_finite():
                balance = None
        except InvalidOperation:
            balance = None
        totals["samples"] += 1
        if previous:
            earlier, cycle, pct, credit = previous
            delta = at - earlier
            if not 0 < delta <= 120000:
                totals["gaps"] += 1
            elif not reset or reset != cycle:
                totals["cycle_breaks"] += 1
            elif not all(type(x) in (int, float) and 0 <= x <= 100 for x in (used, pct)) or used < pct:
                totals["invalid"] += 1
            else:
                totals["covered_ms"] += delta
                totals["weekly_points"] += used - pct
                if credit is not None and balance is not None:
                    totals["credit_ms"] += delta
                    totals["credit_down"] += max(Decimal(0), credit - balance)
                    totals["credit_up"] += max(Decimal(0), balance - credit)
        previous = at, reset, used, balance
    if len(identities) != 1 or None in identities:
        raise ValueError("Missing or mixed account telemetry")
    return {k: float(v) if isinstance(v, Decimal) else v for k, v in totals.items()}


def measure(item, totals, seen, count_tokens):
    p = item["payload"]
    kind = item["type"]
    if kind == "token_usage_record":
        key = p.get("response_id")
        if not key:
            totals["unknown_response"] += 1
            return
        if key in seen:
            totals["duplicate_usage"] += 1
            return
        seen.add(key)
        usage = p["usage"]
        i, c, o = (usage[k] for k in ("input_tokens", "cached_input_tokens", "output_tokens"))
        if not 0 <= c <= i or o < 0 or i + o != usage["total_tokens"]:
            raise ValueError("Invalid native usage record")
        totals.update(requests=1, input=i, cached=c, uncached=i - c, output=o)
    elif kind == "compacted":
        totals["compactions"] += 1
    elif kind == "turn_context":
        totals["turns"] += 1
    elif kind == "response_item":
        if p.get("role") == "user":
            text = "".join(chunk.get("text", "") for chunk in p["content"])
            for width, signature in ((2441, COMMON), (3135, DIRECT)):
                if len(text) >= width and hashlib.sha256(text[-width:].encode()).hexdigest() == signature:
                    totals["legacy_suffix_matches"] += 1
            if "$CODEX_HOME/vibe-guides/" in text and "# MCP-wide capabilities" in text:
                totals["guide_matches"] += 1
        elif p.get("type") in ("function_call_output", "custom_tool_call_output"):
            value = p["output"]
            text = value if isinstance(value, str) else "".join(
                c.get("text", "") for c in value if isinstance(c, dict)
            )
            if text:
                size = count_tokens(text)
                totals.update(tool_results=1, tool_text=size)
                if size > 4000:
                    totals.update(large_results=1, large_text=size)
                if "Inspect original line ranges for details. Exit status is separate." in text:
                    totals["preview_matches"] += 1


def collect(sessions, days, count_tokens):
    if not sessions.is_dir():
        raise ValueError("Native sessions unavailable")
    daily = {d.isoformat(): {role: Counter() for role in ROLES} for d in days}
    earliest = midnight(min(days))
    seen = set()
    unplaced = 0
    # Old threads can resume years after their creation date.
    for path in sessions.rglob("rollout-*.jsonl"):
        if path.is_symlink() or path.stat().st_mtime < earliest:
            continue
        with path.open("rb") as stream:
            first = stream.readline()
            if not first:
                continue
            meta = json.loads(first)
            if meta["type"] != "session_meta":
                raise ValueError("Unexpected native metadata format")
            src = meta["payload"].get("source")
            role = ("ordinary" if src == "vscode" else
                    "review" if src == {"subagent": {"other": "guardian"}} else "other")
            touched = set()
            for raw in stream:
                if not raw.endswith(b"\n"):
                    # Ignore a concurrent partial write only outside completed days.
                    if any(d.encode() in raw[:80] for d in daily):
                        raise ValueError("Incomplete historical record")
                    continue
                if raw.startswith(b'{"timestamp":"') and raw[14:24].decode("ascii") not in daily:
                    continue
                try:
                    item = json.loads(raw)
                except ValueError:
                    if any(d.encode() in raw[:80] for d in daily):
                        raise ValueError("Unreadable record inside requested window") from None
                    unplaced += 1
                    continue
                ts = item["timestamp"]
                if not ts.endswith(("Z", "+00:00")):
                    raise ValueError("Expected UTC native timestamps")
                day = ts[:10]
                if day not in daily:
                    continue
                totals = daily[day][role]
                if day not in touched:
                    totals["active_files"] += 1
                    touched.add(day)
                measure(item, totals, seen, count_tokens)
    return daily, unplaced


def save(path, content):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def summarize(records):
    result = {k: Counter() for k in (*ROLES, "account")}
    for record in records:
        for k, v in result.items():
            v.update(record[k])
    return result


def comparable(before, after):
    indexed = {date.fromisoformat(k).weekday(): v for k, v in before.items()}
    return summarize(indexed[date.fromisoformat(k).weekday()] for k in after), summarize(after.values())


def run(args, today):
    import tiktoken

    if not args.out.is_dir() or args.after < args.before + 7 * DAY:
        raise ValueError("Expected separate seven-day windows and an existing output directory")
    expected = [start + i * DAY for start in (args.before, args.after) for i in range(7)]
    days = [d for d in expected if d < today]
    if len(days) < 7:
        raise ValueError("Baseline is incomplete")
    missing = [d for d in days if not (args.out / f"{d}.json").exists()]
    with sqlite3.connect(args.credits.resolve().as_uri() + "?mode=ro", uri=True) as db:
        query = "SELECT at, account_key, body FROM credit_snapshots WHERE at>=? AND at<? ORDER BY at,id"
        unique = db.execute(
            "SELECT count(DISTINCT account_key) FROM credit_snapshots WHERE at>=? AND at<?",
            (midnight(args.before) * 1000, midnight(days[-1] + DAY) * 1000),
        ).fetchone()[0]
        if unique != 1:
            raise ValueError("No single account for this comparison")
        account_days = {d.isoformat(): account(db.execute(query, (
            midnight(d) * 1000, midnight(d + DAY) * 1000))) for d in missing}
    if missing:
        encoding = tiktoken.get_encoding("o200k_base")
        daily, unplaced = collect(args.sessions, missing, lambda text: len(encoding.encode_ordinary(text)))
        if unplaced:
            print(f"Skipped {unplaced} unreadable records with no matching UTC date")
        for day, roles in daily.items():
            if not sum(c["requests"] for c in roles.values()):
                raise ValueError("No native requests found. Check retention or schema before reporting.")
            save(args.out / f"{day}.json", json.dumps({"day": day, "unplaced_in_scan": unplaced, **roles,
                 "account": account_days[day]}, indent=2, sort_keys=True))
    records = {}
    for d in days:
        row = json.loads((args.out / f"{d}.json").read_text())
        if row["day"] != d.isoformat():
            raise ValueError("Mismatched day receipt")
        records[row["day"]] = row
    before = {k: v for k, v in records.items() if k < args.after.isoformat()}
    after = {k: v for k, v in records.items() if k >= args.after.isoformat()}
    paired, observed = comparable(before, after)
    status = {
        "unplaced_lines_seen": any(r["unplaced_in_scan"] for r in records.values()),
        "baseline_dates": list(before), "observed_dates": list(after),
        "status": "complete" if len(after) == 7 else "collecting",
        "baseline": summarize(before.values()),
        "matched_baseline": paired, "observed": observed,
    }
    save(args.out / "comparison.json", json.dumps(status, indent=2, sort_keys=True))
    save(args.out / "comparison.md", render(status))
    print(f"{len(before)} baseline and {len(after)} observation days")


def render(status):
    def ratio(a, b, scale=1):
        return f"{scale*a/b:,.2f}" if b else "—"

    days = len(status["observed_dates"])
    rows = ["# Vibe context measurements", "",
            f"{days} of 7 observation days complete. Matched rows use the same weekdays.",
            "", "| Window | Stream | Requests | Uncached input / request | Tool tokens / result | "
            "Results over 4k (%) | Compactions / 100 turns | Old suffix matches |",
            "|---|---|---:|---:|---:|---:|---:|---:|"]
    usage = []
    for title, key, n in (("Baseline", "baseline", 7), ("Matched", "matched_baseline", days),
                          ("Observed", "observed", days)):
        if not n:
            continue
        for role in ROLES:
            v = Counter(status[key][role])
            if v["requests"]:
                rows.append(f"| {title} | {role} | {v['requests']:,} | "
                            f"{ratio(v['uncached'], v['requests'])} | {ratio(v['tool_text'], v['tool_results'])} | "
                            f"{ratio(v['large_results'], v['tool_results'], 100)} | "
                            f"{ratio(v['compactions'], v['turns'], 100)} | {v['legacy_suffix_matches']} |")
        a = Counter(status[key]["account"])
        usage.append(f"| {title} | {a['weekly_points'] if a['covered_ms'] else '—'} | "
                     f"{ratio(a['covered_ms'], n * 86400000, 100)} | "
                     f"{a['credit_down'] if a['credit_ms'] else '—'} | {ratio(a['credit_ms'], n * 86400000, 100)} |")
    rows.extend(["", "| Window | Weekly points used | Coverage (%) | Credits down | Credit coverage (%) |",
                 "|---|---:|---:|---:|---:|", *usage, "",
                 "Account totals span all clients. Gaps over two minutes and reset boundaries are excluded.",
                 "Tool text uses o200k_base. Actual request usage comes from native telemetry.",
                 "Task mix, models, cache state and other clients prevent attributing allowance changes to this fix.",
                 "", "Baseline UTC dates " + ", ".join(status["baseline_dates"]),
                 "Observation UTC dates " + (", ".join(status["observed_dates"]) or "pending")])
    if status["unplaced_lines_seen"]:
        rows.append("A scan encountered undated unreadable records. These were excluded from all dates.")
    return "\n".join(rows) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("sessions", "credits", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    for name in ("before", "after"):
        parser.add_argument("--" + name, type=date.fromisoformat, required=True)
    run(parser.parse_args(), datetime.now(timezone.utc).date())
