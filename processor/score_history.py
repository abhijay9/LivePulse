"""Long-term UVQ score history for the web UI's custom time ranges (up to --history_days).

Every scored frame is stored in a SQLite file (on the processor's data volume), together with a
per-minute summary (count, sum, min, max). A query for [start, end] returns at most about
`max_points` points:

  - few enough frames in the range: the frames themselves;
  - otherwise buckets of (end - start) / max_points seconds, each with its mean, min, max and
    frame count - from the frames when buckets are shorter than a minute (ranges up to about a
    day), from the minute summaries when they are longer, so a 30-day query stays fast.

Without a database (no --history_db) the same queries run over the frames held in memory.
Older history in the processor's --output file (scores.jsonl) is imported into an empty database.
"""

import datetime
import json
import logging
import math
import os
import sqlite3
import threading
import time

log = logging.getLogger("processor")
MAX_RANGE = 31 * 86400  # longest range a query may ask for (the UI allows 30 days)

SCHEMA = """
CREATE TABLE IF NOT EXISTS frames (t REAL PRIMARY KEY, score REAL NOT NULL, seq INTEGER) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS minutes (m INTEGER PRIMARY KEY, n INTEGER NOT NULL, sum REAL NOT NULL,
                                    min REAL NOT NULL, max REAL NOT NULL) WITHOUT ROWID;
"""


def bucketize(rows, start, bucket):
    """rows: (t, score) in time order -> [[t_mid, mean, min, max, n]] per bucket of `bucket` seconds."""
    out, key, acc = [], None, None
    for t, s in rows:
        k = int((t - start) // bucket)
        if k != key:
            if acc:
                out.append([round(start + (key + 0.5) * bucket, 3), acc[1] / acc[0], acc[2], acc[3], acc[0]])
            key, acc = k, [0, 0.0, s, s]
        acc[0] += 1; acc[1] += s; acc[2] = min(acc[2], s); acc[3] = max(acc[3], s)
    if acc:
        out.append([round(start + (key + 0.5) * bucket, 3), acc[1] / acc[0], acc[2], acc[3], acc[0]])
    return out


def summarize(points):
    """Overall frame count, mean, min and max of a list of points [t, mean, min, max, n]."""
    n = sum(p[4] for p in points)
    if not n:
        return {"n": 0, "mean": None, "min": None, "max": None}
    return {"n": n, "mean": sum(p[1] * p[4] for p in points) / n,
            "min": min(p[2] for p in points), "max": max(p[3] for p in points)}


def query_rows(rows, start, end, max_points):
    """The query over (t, score) rows in time order (the in-memory fallback)."""
    rows = [(t, s) for t, s in rows if start <= t <= end]
    if len(rows) <= max_points:
        points = [[t, s, s, s, 1] for t, s in rows]
        bucket = 0
    else:
        bucket = (end - start) / max_points
        points = bucketize(rows, start, bucket)
    return {"start": start, "end": end, "bucket": bucket, "points": points, "stats": summarize(points),
            "oldest": rows[0][0] if rows else None}


def round_points(points):
    return [[p[0], round(p[1], 4), round(p[2], 4), round(p[3], 4), p[4]] for p in points]


class ScoreHistory:
    def __init__(self, path, retention_days=30.0):
        self.path = path
        self.retention = retention_days * 86400
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")  # readers don't block the writer
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()
        self.last_prune = 0.0
        self.prune()

    def is_empty(self):
        return self.db.execute("SELECT 1 FROM frames LIMIT 1").fetchone() is None

    # -- writing (scoring thread) ---------------------------------------------
    def add(self, times, scores, seq=None):
        """Stores frames (ignoring ones already stored); returns how many were new."""
        minutes, added = {}, 0
        with self.lock:
            cur = self.db.cursor()
            for t, s in zip(times, scores):
                t, s = round(float(t), 3), float(s)
                cur.execute("INSERT OR IGNORE INTO frames VALUES (?, ?, ?)", (t, s, seq))
                if cur.rowcount != 1:
                    continue  # already stored (a segment scored again after a restart)
                added += 1
                acc = minutes.setdefault(int(t // 60), [0, 0.0, s, s])
                acc[0] += 1; acc[1] += s; acc[2] = min(acc[2], s); acc[3] = max(acc[3], s)
            cur.executemany(
                "INSERT INTO minutes VALUES (?, ?, ?, ?, ?) ON CONFLICT(m) DO UPDATE SET n = n + excluded.n, "
                "sum = sum + excluded.sum, min = MIN(min, excluded.min), max = MAX(max, excluded.max)",
                [(m, *acc) for m, acc in minutes.items()])
            self.db.commit()
        if time.time() - self.last_prune > 3600:
            self.prune()
        return added

    def prune(self):
        """Deletes history older than the retention time."""
        self.last_prune = time.time()
        if not self.retention:
            return
        cutoff = time.time() - self.retention
        with self.lock:
            n = self.db.execute("DELETE FROM frames WHERE t < ?", (cutoff,)).rowcount
            self.db.execute("DELETE FROM minutes WHERE m < ?", (int(cutoff // 60),))
            self.db.commit()
        if n:
            log.info("Score history: deleted %d frames older than %g days", n, self.retention / 86400)

    def import_jsonl(self, path):
        """Fills an empty database from the processor's --output file (per-frame scores and times)."""
        if not os.path.exists(path) or not self.is_empty():
            return
        cutoff = time.time() - self.retention if self.retention else 0
        frames = 0
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                    times = [datetime.datetime.fromisoformat(x).timestamp() for x in rec.get("frame_times") or []]
                    scores = rec.get("per_frame_scores") or []
                except (ValueError, TypeError, AttributeError):
                    continue
                keep = [(t, s) for t, s in zip(times, scores) if t >= cutoff]
                if keep:
                    frames += self.add([t for t, _ in keep], [s for _, s in keep], rec.get("seq"))
        if frames:
            log.info("Score history: imported %d frames from %s", frames, path)

    # -- queries (web UI threads) ---------------------------------------------
    def query(self, start, end, max_points=1500):
        db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)  # own connection: runs beside the writer
        try:
            return self._query(db, start, end, max_points)
        finally:
            db.close()

    def _query(self, db, start, end, max_points):
        oldest = db.execute("SELECT MIN(t) FROM frames").fetchone()[0]
        bucket = (end - start) / max_points
        if bucket < 60:
            n = db.execute("SELECT COUNT(*) FROM frames WHERE t BETWEEN ? AND ?", (start, end)).fetchone()[0]
            if n <= max_points:
                rows = db.execute("SELECT t, score FROM frames WHERE t BETWEEN ? AND ? ORDER BY t",
                                  (start, end)).fetchall()
                points, bucket = [[t, s, s, s, 1] for t, s in rows], 0
            else:
                points = [[round(start + (k + 0.5) * bucket, 3), mean, lo, hi, cnt] for k, mean, lo, hi, cnt in
                          db.execute("SELECT CAST((t - ?) / ? AS INTEGER) AS k, AVG(score), MIN(score), MAX(score), "
                                     "COUNT(*) FROM frames WHERE t BETWEEN ? AND ? GROUP BY k ORDER BY k",
                                     (start, bucket, start, end))]
            stats = summarize(points)
        else:
            # Buckets of whole minutes from the summaries; the partial minutes at both ends of the
            # range come from the frames, so the overall statistics are exact.
            bucket = math.ceil(bucket / 60) * 60
            m0, m1 = math.ceil(start / 60), math.floor(end / 60)  # whole minutes [m0, m1) inside the range
            points = [[round(start + (k + 0.5) * bucket, 3), total / cnt, lo, hi, cnt] for k, total, lo, hi, cnt in
                      db.execute("SELECT CAST((m * 60 - ?) / ? AS INTEGER) AS k, SUM(sum), MIN(min), MAX(max), "
                                 "SUM(n) FROM minutes WHERE m >= ? AND m < ? GROUP BY k ORDER BY k",
                                 (start, bucket, m0, m1))]
            edges = db.execute("SELECT t, score FROM frames WHERE (t >= ? AND t < ?) OR (t >= ? AND t <= ?) "
                               "ORDER BY t", (start, m0 * 60, m1 * 60, end)).fetchall()
            stats = summarize(points + [[t, s, s, s, 1] for t, s in edges])
        return {"start": start, "end": end, "bucket": bucket, "points": round_points(points), "stats": stats,
                "oldest": oldest}
