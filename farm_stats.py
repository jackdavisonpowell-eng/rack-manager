"""Farm stats for the rack voice. Runs on Pantheon CT 110 and only ever READS the farm's database.

  python3 farm_stats.py          serve on port 11532, GET /farm gives the numbers as JSON
  python3 farm_stats.py dump     print the same JSON once (for testing)

Numbers and clip titles only. The database is opened read only for every request and never written
(Jack, 2026-12-10: the rack voice must not be able to touch anything, only tell how things are doing).
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DB = "/srv/farm/farm.db"
PORT = 11532
HOUR, DAY = 3600, 86400
# a post that went wrong sits in one of these states (the farm has no failure time, so we use when it last moved)
BAD = ("failed", "unconfirmed")
# the farm's "main page" has an empty account name; these are the words we use for it
MAIN = {"youtube": "clips", "instagram": "main page", "tiktok": "main page"}


def _open() -> sqlite3.Connection:
    # mode=ro: the connection cannot write. The database is in WAL mode, and newer sqlite can still read it
    # read only when the -shm and -wal files exist (they do while the farm runs).
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
    db.execute("PRAGMA query_only = ON")
    db.row_factory = sqlite3.Row
    return db


def _clock(t: float | None) -> str:
    if not t:
        return "never"
    return time.strftime("%a %I:%M %p", time.localtime(t)).replace(" 0", " ")


def _hour_name(h: int) -> str:
    return f"{(h % 12) or 12} {'AM' if h < 12 else 'PM'}"


def _views(db: sqlite3.Connection, since: float, until: float = 1e12) -> list[dict]:
    """Every YouTube post since a time that has a view count. The farm reads views at 3h, 24h, 72h and 7d;
    the biggest number it has for a post is the newest one. `until` lets callers skip clips too new to have counted yet."""
    rows = db.execute(
        """SELECT p.id, p.account, p.posted_at, i.title, MAX(m.value) AS views
           FROM posts p
           JOIN metrics m ON m.post_id = p.id AND m.metric IN ('data_views', 'views')
           LEFT JOIN items i ON i.n = p.item_n
           WHERE p.platform = 'youtube' AND p.state = 'posted' AND p.posted_at >= ? AND p.posted_at <= ?
           GROUP BY p.id""", (since, until)).fetchall()
    return [dict(r) for r in rows]


def _clip(r: dict) -> dict:
    return {"title": r["title"] or "(no title)", "views": int(r["views"]),
            "channel": r["account"] or MAIN["youtube"], "posted": _clock(r["posted_at"])}


def gather(now: float | None = None) -> dict:
    now = now or time.time()
    lt = time.localtime(now)
    midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    db = _open()
    try:
        accounts = []
        rows = db.execute(
            """SELECT platform, account,
                  SUM(state='posted' AND posted_at >= :mid) AS today,
                  SUM(state='posted' AND posted_at >= :wk) AS week,
                  SUM(state='queued') AS queued,
                  SUM(state IN ('failed','unconfirmed')
                      AND COALESCE(started_at, retry_at, created_at, 0) >= :day) AS failed_24h,
                  MAX(CASE WHEN state='posted' THEN posted_at END) AS last_post
               FROM posts GROUP BY platform, account ORDER BY platform, account""",
            {"mid": midnight, "wk": now - 7 * DAY, "day": now - DAY}).fetchall()
        for r in rows:
            accounts.append({
                "platform": r["platform"], "account": r["account"] or MAIN.get(r["platform"], "main page"),
                "posted_today": r["today"] or 0, "posted_7d": r["week"] or 0, "queued": r["queued"] or 0,
                "failed_24h": r["failed_24h"] or 0,
                "last_post": _clock(r["last_post"]), "last_post_ago_hours": round((now - r["last_post"]) / HOUR, 1) if r["last_post"] else None,
            })

        recent = _views(db, now - 7 * DAY)
        recent.sort(key=lambda r: r["views"], reverse=True)
        best = [_clip(r) for r in recent[:3]]
        # worst: only clips a full day old, so a clip posted an hour ago is not called a flop
        old = sorted(_views(db, now - 7 * DAY, now - DAY), key=lambda r: r["views"])
        worst = [_clip(r) for r in old[:3]] if len(old) > 3 else []

        # which hour of the day (local time) gets the most views per clip, from clips with views in the last 14 days
        by_hour: dict[int, list[int]] = {}
        for r in _views(db, now - 14 * DAY, now - DAY):
            by_hour.setdefault(time.localtime(r["posted_at"]).tm_hour, []).append(int(r["views"]))
        hours = [{"hour": _hour_name(h), "clips": len(v), "avg_views": round(sum(v) / len(v))}
                 for h, v in sorted(by_hour.items()) if len(v) >= 2]
        hours.sort(key=lambda x: x["avg_views"], reverse=True)

        notes = []
        n_views = db.execute("SELECT COUNT(DISTINCT post_id) FROM metrics WHERE platform != 'youtube'").fetchone()[0]
        if not n_views:
            notes.append("Instagram and TikTok view counts are not stored (the tokens can't read them), only YouTube views are.")
        stuck = db.execute("SELECT COUNT(*) FROM posts WHERE state IN ('failed','unconfirmed')").fetchone()[0]
    finally:
        db.close()
    return {
        "as_of": _clock(now), "accounts": accounts,
        "youtube_clips_with_views_7d": len(recent), "best_clips_7d": best, "worst_clips_7d": worst,
        "best_hours_youtube": hours[:3], "worst_hours_youtube": hours[::-1][:2] if len(hours) > 3 else [],
        "posts_stuck_failed_all_time": stuck, "notes": notes,
    }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # only GET, only /farm
        if self.path.split("?")[0] != "/farm":
            self.send_error(404)
            return
        try:
            body = json.dumps(gather()).encode()
            code = 200
        except Exception as e:
            body = json.dumps({"error": f"{type(e).__name__}: {e}"}).encode()
            code = 500
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    if sys.argv[1:] == ["dump"]:
        print(json.dumps(gather(), indent=1))
    else:
        ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
