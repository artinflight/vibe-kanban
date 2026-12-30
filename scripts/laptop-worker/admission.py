"""Independent resource checks. No grant, dispatch, reservation or settings writes."""
import datetime as dt
import http.client
import json
import math
from pathlib import Path
import subprocess
import time

import allowance
import ordinary

SSH = [
    "/usr/bin/ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
    "-oClearAllForwardings=yes", "-oForwardAgent=no", "-oConnectTimeout=8", "laptop-worker",
]


def get(path):
    conn = http.client.HTTPConnection("127.0.0.1", 4177, timeout=2)
    try:
        conn.request("GET", "/api/" + path)
        response = conn.getresponse()
        raw = response.read(131073)
        if (response.status != 200 or len(raw) > 131072
                or response.getheader("Content-Type", "").split(";")[0] != "application/json"):
            raise ValueError("CU response unavailable")
        return json.loads(raw)
    finally:
        conn.close()


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def fresh_for(value, now):
    if value.get("fresh") is not True:
        return 0
    start = dt.datetime.fromisoformat(value["observedAt"])
    end = dt.datetime.fromisoformat(value["expiresAt"])
    if start <= now < end <= start + dt.timedelta(seconds=60):
        return (end - now).total_seconds()
    return 0


def budget_seconds(body, now, reserve):
    """Same veto as the Composer host worker. A positive TTL is never a grant."""
    weekly = body.get("weeklyCredits") or {}
    allowance = body.get("normalAllowance") or {}
    if (body.get("contractVersion") != "account-credit-budget-v1"
            or body.get("scope") != "all-account-use" or body.get("unit") != "credit"
            or weekly.get("contractVersion") != "weekly-credit-allocation-v1"
            or weekly.get("unit") != "credit" or allowance.get("fresh") is not True
            or "overnight" not in weekly):
        return 0
    # CU derives this flag only from an overnight authorization. An explicit
    # null without such a checkpoint cannot grant credit work. Included usage
    # still requires affirmative native permission on the actual process.
    stop = body["admission"]["stopLaunchingMoreTurns"]
    if stop is not False and not (stop is None and weekly["overnight"] is None):
        return 0
    for key in ("weekly", "shortWindow"):
        if key == "shortWindow" and allowance.get(key) is None:
            continue
        used = allowance[key]["usedPercent"]
        if not number(used) or not 0 <= used < 100:
            return 0
    if allowance["weekly"]["usedPercent"] >= 100-reserve:
        return 0
    age = (now - dt.datetime.fromisoformat(body["observedAt"])).total_seconds()
    if not 0 <= age < 60:
        return 0
    seconds = min(5, 60-age)
    night = weekly.get("overnight")
    if night is not None:
        if (night.get("contractVersion") != "overnight-credit-checkpoint-v1"
                or night.get("stopLaunchingMoreTurns") is not False):
            return 0
        seconds = min(seconds, fresh_for(night, now))
    return seconds


def assess(mobile, capacity, credits, now, reserve):
    """Report quota and paid-credit states separately. Never fill missing values."""
    if not isinstance(mobile.get("weekly"), dict) or not mobile.get("checkedAt"):
        return dict(weekly_remaining_percent=None, protected_reserve_percent=reserve,
                    budget_ttl_s=0, holds=["weekly_observation_unknown"])
    if not isinstance(capacity, dict) or not capacity.get("observedAt"):
        return dict(weekly_remaining_percent=None, protected_reserve_percent=reserve,
                    budget_ttl_s=0, holds=["capacity_not_authoritative"])
    weekly = mobile["weekly"]
    checked = dt.datetime.fromisoformat(mobile["checkedAt"])
    reset = dt.datetime.fromisoformat(weekly["resetsAt"])
    used, minutes = weekly["usedPercent"], weekly["windowMinutes"]
    age = (now - checked).total_seconds()
    current = (mobile["fresh"] is True and 0 <= age < 60
               and number(minutes) and 10080 <= minutes <= 20160
               and now < reset <= now + dt.timedelta(minutes=minutes + 1)
               and number(used) and 0 <= used <= 100)
    holds = []
    if not current:
        holds.append("weekly_observation_unknown")
    elif used >= 97:
        holds.append("weekly_pause")
    elif 100-used <= reserve:
        holds.append("protected_reserve")
    # This pilot rejects scheduled executions in the writer. Keep background
    # and paid-work decisions visible without using them as a foreground grant.
    if capacity.get("authoritative") is not True:
        holds.append("capacity_not_authoritative")
    capacity_age = (now - dt.datetime.fromisoformat(capacity["observedAt"])).total_seconds()
    if capacity.get("fresh") is not True or not 0 <= capacity_age < 60:
        holds.append("capacity_stale")
    allowance = credits.get("normalAllowance") or {}
    if (capacity.get("weeklyUsedPercent") != used
            or allowance.get("weekly") != weekly
            or allowance.get("shortWindow") != mobile.get("shortWindow")
            or allowance.get("shortWindowStatus") != mobile.get("shortWindowStatus")):
        holds.append("allowance_disagreement")
    short = mobile.get("shortWindow")
    if short is None:
        if mobile.get("shortWindowStatus") != "not_reported":
            holds.append("short_window_unknown")
    elif (not number(short.get("usedPercent")) or not 0 <= short["usedPercent"] < 90
          or dt.datetime.fromisoformat(short["resetsAt"]) <= now):
        holds.append("short_window_unavailable")
    ttl = min(budget_seconds(credits, now, reserve), max(0, 60-age), max(0, 60-capacity_age),
              max(0, (reset-now).total_seconds()))
    if not ttl:
        holds.append("ordinary_allowance_unavailable_or_stopped")
    return dict(weekly_remaining_percent=100-used if current else None,
                weekly_age_s=round(age, 1), capacity_reason=capacity.get("reason"),
                protected_reserve_percent=reserve, scheduled_enabled=capacity.get("enabled"),
                scheduled_can_run=capacity.get("canRun"),
                weekly_credit_reason=(credits.get("weeklyCredits") or {}).get("reason"),
                credit_hold=(capacity.get("creditBudget") or {}).get("hold"),
                credit_stop=(credits.get("admission") or {}).get("stopLaunchingMoreTurns"),
                budget_ttl_s=ttl, holds=holds)


def readback(meter=None):
    mobile = get("mobile/control")
    capacity, credits = get("capacity")["capacity"], get("credits/budget")
    now = dt.datetime.now(dt.timezone.utc)
    state = assess(mobile, capacity, credits, now, ordinary.reserve())
    if state["holds"]:
        state.update(laptop_matched=False, budget_ttl_s=0)
        return state
    row = allowance.latest()
    meter = meter or allowance.Meter()
    observed = dt.datetime.now(dt.timezone.utc)
    ttl = meter.observe(row, mobile, observed)
    remaining = min(ttl, state["budget_ttl_s"] - (observed-now).total_seconds())
    if remaining <= 0 or observed < now:
        remaining = 0
        state["holds"].append("allowance_expired_during_readback")
    state.update(cu_codex_observed_at=row["timestamp"], short_window=row["shortWindowStatus"],
                 laptop_matched=meter.matched, budget_ttl_s=remaining)
    return state


def production_demand(jobs, dispatcher_active):
    """Interpret only the scheduler's exact per-host refusal from worker_inputs."""
    if not isinstance(jobs, list):
        raise ValueError("production inventory unavailable")
    refused = "laptop: FFmpeg or input unavailable to Laptop worker"
    waiting = unavailable = 0
    reserved = False
    for job in jobs:
        host = job["host"]
        if host not in (None, "desktop", "laptop"):
            raise ValueError("unknown production host")
        reserved |= host == "laptop"
        if job["app"] != "ffmpeg" or host == "desktop":
            continue
        if job["state"] != "queued":
            if host is None:
                raise ValueError("unassigned production job")
            continue
        # Reservations, validation, transient errors and ambiguous notes win.
        # Never cache a refusal across heartbeats or modify a production job.
        if (dispatcher_active and host is None and job.get("note") == refused
                and job.get("receipt", False) is None and job.get("started", False) is None):
            unavailable += 1
        else:
            waiting += 1
    return dict(laptop_reserved=reserved, waiting_ffmpeg=waiting,
                unavailable_ffmpeg=unavailable, dispatcher_active=dispatcher_active)


def queue_status():
    result = subprocess.check_output(["/home/mcp/.local/bin/aif-production", "status"],
                                     timeout=4, stderr=subprocess.DEVNULL)
    active = subprocess.run(["systemctl", "--user", "is-active", "--quiet",
                             "aif-premiere.service"], timeout=2).returncode == 0
    return production_demand(json.loads(result), active)


def sample_host():
    code = Path(__file__).with_name("windows_capacity.py").read_bytes()
    return json.loads(subprocess.check_output(SSH + ["python -I -B -"], input=code, timeout=25))


def production_busy(state):
    return (state["dispatcher_active"] is not True or state["laptop_reserved"]
            or state["waiting_ffmpeg"] > 0)


def resources_clear(sample):
    # Conservative headroom for the pilot. A snapshot never proves concurrency.
    return (sample["worker_busy"] is False and sample["production_processes"] == 0
            and sample["free_gib"] >= 35 and sample["available_mib"] >= 4096
            and len(sample["cpu_percent"]) == 4
            and all(number(v) and 0 <= v < 75 for v in sample["cpu_percent"]))


def check(preflight=False, *, meter, job, branch):
    if production_busy(queue_status()):
        raise RuntimeError("production work takes priority")
    if preflight:
        if not resources_clear(sample_host()):
            raise RuntimeError("no Laptop headroom")
        if production_busy(queue_status()):
            raise RuntimeError("production demand changed during sampling")
    ordinary.verify(job, branch)
    state = readback(meter)
    if state["holds"]:
        raise RuntimeError("CU hold")
    return time.monotonic() + state["budget_ttl_s"]


if __name__ == "__main__":
    # Deliberately no launch option. Missing evidence is reported independently.
    report = {"launch_granted": False}
    for name, read in [("cu", readback), ("production", queue_status), ("windows", sample_host)]:
        try:
            report[name] = read()
        except Exception as error:
            report[name] = {"unknown": type(error).__name__}
    if not any("unknown" in report[k] for k in ("cu", "production", "windows")):
        report["headroom_clear"] = resources_clear(report["windows"])
        report["production_clear"] = not production_busy(report["production"])
    print(json.dumps(report, sort_keys=True))
