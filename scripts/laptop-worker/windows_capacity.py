"""Read-only Windows sampling. Run over laptop-worker SSH, never as administrator."""
import ctypes as c
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import time


class Memory(c.Structure):
    _fields_ = [("size", c.c_uint32), ("load", c.c_uint32)] + [
        (key, c.c_uint64) for key in ("total", "available", "page", "page_free",
                                      "virtual", "virtual_free", "extended")]


def ticks():
    idle, kernel, user = (c.c_uint64() for _ in range(3))
    if not c.windll.kernel32.GetSystemTimes(c.byref(idle), c.byref(kernel), c.byref(user)):
        raise OSError("CPU measurement unavailable")
    return idle.value, kernel.value + user.value


def measure():
    root = Path(r"C:\ProgramData\VibeWorker")
    heartbeat = json.loads((root / "state/heartbeat.json").read_bytes())
    age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(heartbeat["at"])).total_seconds()
    if not (0 <= age <= 45 and heartbeat["administrator"] is False
            and heartbeat["account"].lower() == os.getlogin().lower() == "vibeworker"):
        raise RuntimeError("Worker ownership or availability changed")
    # No process arguments or other users' job details leave this host.
    busy = json.loads(subprocess.check_output([
        "pwsh.exe", "-NoProfile", "-NonInteractive", "-Command",
        "$ErrorActionPreference='Stop'; $all=@(Get-Process | Where-Object {"
        "$_.ProcessName -in 'ffmpeg','ffprobe','aerender','AfterFX','Adobe Premiere Pro',"
        "'Photoshop','Lightroom','Topaz Video AI'});"
        "$ff=@($all | Where-Object {$_.ProcessName -eq 'ffmpeg'});"
        "@{production=$all.Count; ffmpeg=$ff.Count;"
        "bytes=[long](($ff | Measure-Object WorkingSet64 -Sum).Sum)} | ConvertTo-Json -Compress"],
        timeout=8, text=True))
    memory = Memory()
    memory.size = c.sizeof(memory)
    if not c.windll.kernel32.GlobalMemoryStatusEx(c.byref(memory)):
        raise OSError("Memory measurement unavailable")
    samples = []
    idle, total = ticks()
    for _ in range(4):
        time.sleep(0.5)
        new_idle, new_total = ticks()
        samples.append(round(100 * (1 - (new_idle - idle) / (new_total - total)), 1))
        idle, total = new_idle, new_total
    return dict(cpu_percent=samples, logical_cpus=os.cpu_count(),
                available_mib=memory.available >> 20, total_mib=memory.total >> 20,
                free_gib=shutil.disk_usage(root).free >> 30,
                production_processes=int(busy["production"]), ffmpeg_processes=int(busy["ffmpeg"]),
                ffmpeg_working_set_mib=int(busy["bytes"]) >> 20,
                worker_busy=heartbeat["job"] is not None
                or any((root / "queue").glob("*.json")))


if __name__ == "__main__":
    print(json.dumps(measure()))
