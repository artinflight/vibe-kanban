"""Cross-check CU's included Codex allowance with the admitted Laptop process."""
from contextlib import closing
import datetime as dt
import hashlib
import json
import math
import re
import sqlite3

from accounting import CU_DB


def require(ok):
    if not ok:
        raise ValueError("Codex allowance unverified")


def latest(db=CU_DB):
    # No provider refresh. Never fall back to an older, more favorable sample.
    with closing(sqlite3.connect(db.as_uri()+"?mode=ro", uri=True, timeout=1)) as conn:
        row = conn.execute("SELECT id,timestamp,body FROM allowance "
                           "ORDER BY timestamp DESC LIMIT 1").fetchone()
    require(row and hashlib.sha256(row[2].encode()).hexdigest() == row[0])
    value = json.loads(row[2])
    require(value["timestamp"] == row[1] and value["poolId"] == "codex"
            and value["source"] == "account/rateLimits/read"
            and re.fullmatch("[0-9a-f]{64}", value["accountKey"]))
    return value


def window(value, now, weekly):
    used = value["usedPercent"]
    minutes = value["windowMinutes"]
    require(type(used) in (int, float) and math.isfinite(used) and 0 <= used <= 100)
    require(type(minutes) is int and (10080 <= minutes <= 20160 if weekly else 0 < minutes < 1440))
    end = dt.datetime.fromisoformat(value["resetsAt"])
    require(now < end <= now + dt.timedelta(minutes=minutes+1))
    return used, minutes, end


def windows(value, now):
    week = window(value["weekly"], now, True)
    short = value["shortWindow"]
    require(value["shortWindowStatus"] == ("reported" if short is not None else "not_reported"))
    return week, window(short, now, False) if short is not None else None


def native(raw, now):
    # Mirror CU's regular Codex pool. Ignore wallets and all other products.
    account = raw["accountId"]
    require(isinstance(account, str) and account.strip())
    require(raw.get("ordinaryUsageAllowed") is True)
    buckets = raw.get("rateLimitsByLimitId") or {}
    bucket = buckets["codex"] if "codex" in buckets else raw["rateLimits"]
    for active in (raw["rateLimits"], bucket):
        require(active.get("limitId") in ("codex", "", None)
                and active.get("planType") in ("plus", "pro", "prolite", "promax")
                and active.get("spendControlReached") is False
                and active.get("rateLimitReachedType") is None)
        individual = active.get("individualLimit")
        if individual is not None:
            left, reset = individual["remainingPercent"], individual["resetsAt"]
            require(type(left) in (int, float) and 0 < left <= 100
                    and type(reset) is int and reset > now.timestamp())
        require(all(active[k] == bucket[k] for k in ("primary", "secondary")))
    result = {}
    for item in (bucket["primary"], bucket["secondary"]):
        if item is None:
            continue
        minutes, reset = item["windowDurationMins"], item["resetsAt"]
        require(type(minutes) is int and type(reset) is int)
        weekly = minutes >= 10080
        require(weekly not in result)
        result[weekly] = window(dict(usedPercent=item["usedPercent"], windowMinutes=minutes,
                                     resetsAt=dt.datetime.fromtimestamp(
                                         reset, dt.timezone.utc).isoformat()), now, weekly)
    return hashlib.sha256(account.encode()).hexdigest(), (result[True], result.get(False))


class Meter:
    """One execution only. An observation is evidence, never dispatch permission."""
    def __init__(self):
        self.key = self.cycle = self.observed = None
        self.matched = False

    def observe(self, row, mobile, now):
        at = dt.datetime.fromisoformat(row["timestamp"])
        age = (now-at).total_seconds()
        require(0 <= age < 60 and at == dt.datetime.fromisoformat(mobile["checkedAt"])
                and mobile["fresh"] is True)
        counters = windows(row, now)
        require(counters == windows(mobile, now))
        key = row["accountKey"]
        cycle = tuple(w[1:] if w else None for w in counters)
        if self.key is not None:
            require(self.key == key and self.cycle == cycle and at >= self.observed)
        self.key, self.cycle, self.observed = key, cycle, at
        self.counters = counters
        return min(60-age, *((w[2]-now).total_seconds() for w in counters if w))

    def verify(self, raw):
        now = dt.datetime.now(dt.timezone.utc)
        require(self.observed is not None and 0 <= (now-self.observed).total_seconds() < 60)
        require(native(raw, now) == (self.key, self.counters))
        self.matched = True
