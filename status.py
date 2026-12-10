"""What the rack can see. Every check here only looks: HTTP GETs, nvidia-smi, systemctl is-active, files in /proc.
Nothing in this file can change anything (Jack, 2026-12-10: "I don't want it to be able to really touch anything").

snapshot()  the full picture, handed to the brain with every question (a few seconds old at most)
quick()     one short line for the bottom of the screen
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import subprocess
import time
import urllib.request

ENGINES = [
    ("pascal copy A, Qwen4 35B", "http://127.0.0.1:11462/health"),
    ("pascal copy B, Qwen4 35B (this screen's brain)", "http://127.0.0.1:11464/health"),
    ("volta, Jack's main brain", "http://volta:11460/health"),
]
SERVICES = [
    ("AUTOGOD core on Pantheon (CT 110)", "http://pantheon:11500/health"),
    ("speech to text on pascal (Kyutai)", "http://127.0.0.1:11471/health"),
    ("talking voice on pascal (Kokoro)", "http://127.0.0.1:11472/health"),
    ("prompt autocomplete on pascal", "http://127.0.0.1:11473/health"),
]
UNITS = [
    ("farm-whisper", "farm transcriber on pascal"),
    ("rackcam-record", "rack camera recording"),
    ("rackeye", "walk-in greeter"),
]
ROOM = "/run/rackeye/state.json"
FARM_URL = "http://ct110:11532/farm"   # farm_stats.py on CT 110, read only, straight over the lab VLAN
                                             # (Pantheon's tailnet address only forwards a fixed list of ports)


def _clock(t: float | None = None) -> str:
    return time.strftime("%I:%M %p", time.localtime(t)).lstrip("0")


def _get(url: str, timeout: float = 2.0) -> dict:
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def _health(name: str, url: str) -> str:
    try:
        d = _get(url)
    except Exception as e:
        return f"{name}: DOWN (no answer: {type(e).__name__})"
    ok = d.get("status") == "ok" or d.get("ok") is True
    model = d.get("model")
    return f"{name}: {'up' if ok else 'answering but NOT ok'}" + (f", running {model}" if model else "")


def _pascal() -> str:
    up = float(open("/proc/uptime").read().split()[0])
    mem = {k: int(v.split()[0]) for k, v in (ln.split(":", 1) for ln in open("/proc/meminfo"))}
    used = (mem["MemTotal"] - mem["MemAvailable"]) / 2**20
    disk = shutil.disk_usage("/")
    return (f"pascal (this box): up {int(up // 86400)} days {int(up % 86400 // 3600)} hours, "
            f"CPU load {os.getloadavg()[1]:.1f} of {os.cpu_count()} cores, RAM {used:.0f} of {mem['MemTotal'] / 2**20:.0f} GB, "
            f"main disk {disk.used / disk.total:.0%} full")


def _gpus() -> str:
    p = subprocess.run(["nvidia-smi", "--query-gpu=index,name,utilization.gpu,temperature.gpu,memory.used,memory.total",
                        "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5)
    if p.returncode != 0:
        return f"pascal GPUs: nvidia-smi failed ({p.stderr.strip()[:80]})"
    out = []
    for ln in p.stdout.strip().splitlines():
        i, name, util, temp, used, total = [x.strip() for x in ln.split(",")]
        out.append(f"GPU {i} {name}: {util}% busy, {temp} C, {float(used) / 1024:.1f} of {float(total) / 1024:.0f} GB memory")
    return "pascal GPUs: " + "; ".join(out)


def _units() -> str:
    p = subprocess.run(["systemctl", "is-active", *[u for u, _ in UNITS]], capture_output=True, text=True, timeout=5)
    states = p.stdout.split()
    return "; ".join(f"{what}: {'running' if s == 'active' else s.upper()}" for (_, what), s in zip(UNITS, states))


def _room() -> str:
    try:
        d = json.load(open(ROOM))
    except Exception as e:
        return f"rack room camera: can't read it ({type(e).__name__})"
    since = f" since {_clock(d['since'])}" if d.get("since") else ""
    return f"rack room: {d.get('room', 'unknown')}{since}, camera {d.get('camera', 'unknown')}"


def farm_lines(d: dict) -> list[str]:
    """Turns the farm stats JSON (from farm_stats.py on CT 110) into plain lines. No network in here, so it can be tested."""
    if d.get("error"):
        return [f"farm stats: the farm answered with an error ({d['error'][:80]})"]
    out = []
    for a in d.get("accounts", []):
        who = f"farm {a['platform']} {a['account']}"
        if a.get("last_post_ago_hours") is None:        # never posted: a new channel, not a stuck one
            out.append(f"{who}: new channel, hasn't posted anything yet, {a['queued']} queued")
            continue
        if a["posted_7d"] == 0 and a["posted_today"] == 0:
            out.append(f"{who}: nothing posted in the last 7 days, {a['queued']} queued")
            continue
        s = f"{who}: posted {a['posted_today']} today, {a['posted_7d']} this week, {a['queued']} queued, last post {a['last_post']}"
        if a.get("failed_24h"):
            s += f", {a['failed_24h']} FAILED in the last 24 hours"
        out.append(s)

    def clip(c):
        return f"\"{c['title']}\" ({c['channel']}, {c['views']:,} views, posted {c['posted']})"
    n = d.get("youtube_clips_with_views_7d", 0)
    if d.get("best_clips_7d"):
        out.append(f"farm YouTube views, {n} clips counted this week. best: " + "; ".join(clip(c) for c in d["best_clips_7d"]))
    if d.get("worst_clips_7d"):
        out.append("farm YouTube weakest clips over a day old: " + "; ".join(clip(c) for c in d["worst_clips_7d"]))
    hrs = d.get("best_hours_youtube", [])
    if hrs:
        out.append("farm best posting hours on YouTube (average views): " + ", ".join(f"{h['hour']} {h['avg_views']:,} ({h['clips']} clips)" for h in hrs))
    if d.get("worst_hours_youtube"):
        out.append("farm worst posting hours: " + ", ".join(f"{h['hour']} {h['avg_views']:,}" for h in d["worst_hours_youtube"]))
    if d.get("posts_stuck_failed_all_time"):
        out.append(f"farm has {d['posts_stuck_failed_all_time']} posts stuck in failed")
    out.extend("farm note: " + x for x in d.get("notes", []))
    return out


def _farm() -> str:
    try:
        return "\n  ".join(farm_lines(_get(FARM_URL, timeout=3.0)))
    except Exception as e:
        return f"farm stats: DOWN (no answer: {type(e).__name__})"


def snapshot() -> str:
    jobs = [(_health, n, u) for n, u in ENGINES + SERVICES] + [(_pascal,), (_gpus,), (_units,), (_room,), (_farm,)]
    with concurrent.futures.ThreadPoolExecutor(len(jobs)) as ex:
        futs = [ex.submit(f, *a) for f, *a in jobs]
        lines = []
        for (f, *_), fut in zip(jobs, futs):
            try:
                lines.append(fut.result(timeout=8))
            except Exception as e:
                lines.append(f"{f.__name__.strip('_')} check failed: {type(e).__name__}")
    return f"Checked at {_clock()}.\n" + "\n".join("- " + ln for ln in lines)


def quick() -> str:
    """'pascal brain up · volta up · core up' in words, never color alone (Jack is colorblind)."""
    checks = [("brain", ENGINES[1][1]), ("volta", ENGINES[2][1]), ("core", SERVICES[0][1])]

    def one(c):
        try:
            _get(c[1], timeout=2.0)
            return f"{c[0]} up"
        except Exception:
            return f"{c[0]} DOWN"
    with concurrent.futures.ThreadPoolExecutor(len(checks)) as ex:
        return "  ·  ".join(ex.map(one, checks))


if __name__ == "__main__":
    print(snapshot())
    print()
    print(quick())
