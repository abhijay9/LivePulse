"""Smart recording: record the HLS buffer around a UVQ quality drop.

Trigger: frames are grouped into consecutive, non-overlapping windows of
--rec_window seconds (2 s). The windows start at each segment's start, so a
segment's windows are complete - and evaluated - when it is scored; a
segment that isn't a whole number of windows long gets its last window
stretched or shortened (6.04 s -> two 2 s windows and one 2.04 s window).
When a window is complete, its mean score is compared with the baseline - the mean
score of the frames in the preceding --rec_baseline seconds (30 s). A window
mean below `baseline x (1 - T/100)` is a drop; t0 is the time of the window's
first frame. That level is frozen as trigger_level, and the degradation period
lasts until a window's mean is back at or above it: only then does the
detector re-arm, so one long dip makes one recording, and windows during a
dip are kept out of the baseline.

Recording: at wall-clock time t0 + M the ingestor is asked (POST
/api/recordings) for the window [t0 + M - N, t0 + M]. The ingestor waits until
the segment containing t0 + M is complete, lists every buffered segment
overlapping the window - whole segments, clipped to what its buffer still
holds - in a new playlist next to the live one, and keeps those segments.
Nothing is copied or re-encoded.

Frame times are the segments' EXT-X-PROGRAM-DATE-TIME, which the ingestor
writes, so t0 is on the ingestor's clock.
"""

import collections
import json
import logging
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("processor")
LIMITS = {"threshold": (1.0, 90.0), "wait": (0.0, 600.0), "duration": (1.0, 3600.0)}


class SmartRecorder:
    def __init__(self, api_url, public_base, store, enabled=True, threshold=10.0, wait=10.0, duration=30.0,
                 baseline_seconds=30.0, window_seconds=2.0, min_baseline_frames=5):
        self.api_url = api_url.rstrip("/")
        self.public_base = public_base
        self.store = store
        self.config = {"enabled": enabled, "threshold": threshold, "wait": wait, "duration": duration}
        self.baseline_seconds = baseline_seconds
        self.window_seconds = window_seconds
        self.min_baseline_frames = min_baseline_frames
        self.history = collections.deque()  # (t, score) within the baseline window
        self.window = []  # (t, score) of the window being filled
        self.window_key = None  # identifies that window: (segment start, index in the segment)
        self.segment = None  # (start, number of windows) of the segment being scored
        self.armed = True
        self.trigger_level = None  # threshold of the last trigger, for re-arming
        self.lock = threading.Lock()
        self.recordings = []  # dicts, oldest first
        self.publish()

    # -- configuration (from the UI) ------------------------------------------
    def set_config(self, changes):
        with self.lock:
            new = dict(self.config)
            if "enabled" in changes:
                new["enabled"] = bool(changes["enabled"])
            for key, (lo, hi) in LIMITS.items():
                if key in changes:
                    value = float(changes[key])
                    if not lo <= value <= hi:
                        raise ValueError(f"{key} must be between {lo:g} and {hi:g}")
                    new[key] = value
            self.config = new
        log.info("Smart recording: %s", "T=%g%% M=%gs N=%gs" % (new["threshold"], new["wait"], new["duration"])
                 if new["enabled"] else "off")
        self.publish()
        return new

    def publish(self):
        with self.lock:
            self.store.update_status(recording_config=dict(self.config, baseline_seconds=self.baseline_seconds,
                                                                   window_seconds=self.window_seconds),
                                     recordings=[dict(r) for r in self.recordings[-200:]],
                                     public_hls_base=self.public_base)

    # -- detection (scoring thread) -------------------------------------------
    def reset(self):
        """A new stream: forget the old baseline."""
        self.history.clear()
        self.window = []
        self.window_key = None
        self.armed = True

    def begin_segment(self, start, duration):
        """The frames that follow belong to a segment starting at `start` (epoch seconds)."""
        self.end_segment()
        self.segment = (start, max(1, round(duration / self.window_seconds)))

    def end_segment(self):
        """The segment is scored: its last window is complete."""
        if self.window:
            self._close_window()

    def on_frames(self, times, scores):
        for t, s in zip(times, scores):
            self.on_frame(float(t), float(s))

    def on_frame(self, t, score):
        if self.window and t < self.window[-1][0]:  # time went backwards (new stream / clock jump)
            self.reset()
        if self.segment:
            start, count = self.segment
            key = (start, min(max(0, math.floor((t - start) / self.window_seconds + 1e-6)), count - 1))
        else:  # no segment boundaries known: whole multiples of the window length
            key = (None, math.floor(t / self.window_seconds))
        if self.window and key != self.window_key:
            self._close_window()
        self.window_key = key
        self.window.append((t, score))

    def _close_window(self):
        frames, self.window = self.window, []
        t0 = frames[0][0]
        mean = sum(s for _, s in frames) / len(frames)
        hist = self.history
        while hist and hist[0][0] < t0 - self.baseline_seconds:
            hist.popleft()
        if not self.armed:
            if mean < self.trigger_level:
                return  # still degraded: keep the dip out of the baseline
            self.armed = True  # recovered: the next drop can trigger again
        elif len(hist) >= self.min_baseline_frames:
            baseline = sum(s for _, s in hist) / len(hist)
            level = baseline * (1 - self.config["threshold"] / 100.0)
            if self.config["enabled"] and mean < level:
                self.armed = False
                self.trigger_level = level
                self.trigger(t0, mean, baseline)
                return
        hist.extend(frames)

    # -- recording ------------------------------------------------------------
    def trigger(self, t0, score, baseline):
        cfg = dict(self.config)
        with self.lock:
            number = len(self.recordings) + 1
            rec = {"number": number, "t0": round(t0, 3), "score": round(score, 4), "baseline": round(baseline, 4),
                   "drop_pct": round(100 * (1 - score / baseline), 1), "threshold": cfg["threshold"],
                   "wait": cfg["wait"], "duration": cfg["duration"], "status": "waiting",
                   "record_at": round(t0 + cfg["wait"], 3)}
            self.recordings.append(rec)
        log.info("Smart recording #%d: %gs mean UVQ %.3f is %.1f%% below the %.0fs baseline %.3f; "
                 "recording at t0+%gs", number, self.window_seconds, score, rec["drop_pct"], self.baseline_seconds,
                 baseline, cfg["wait"])
        self.publish()
        threading.Thread(target=self._record, args=(rec,), name=f"recording-{number}", daemon=True).start()

    def _record(self, rec):
        end = rec["t0"] + rec["wait"]
        delay = end - time.time()
        if delay > 0:
            time.sleep(delay)
        self._update(rec, status="recording")
        body = json.dumps({"start": end - rec["duration"], "end": end,
                           "meta": {"number": rec["number"], "t0": rec["t0"], "score": rec["score"],
                                    "baseline": rec["baseline"]}}).encode()
        req = urllib.request.Request(f"{self.api_url}/recordings", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                info = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("error", str(e))
            except ValueError:
                msg = str(e)
            log.warning("Smart recording #%d failed: %s", rec["number"], msg)
            self._update(rec, status="failed", error=msg)
            return
        except Exception as e:
            log.warning("Smart recording #%d failed: %s (is %s reachable?)", rec["number"], e, self.api_url)
            self._update(rec, status="failed", error=str(e))
            return
        url = urllib.parse.urljoin(self.public_base, info["playlist"])
        self._update(rec, status="ready", playlist=info["playlist"], url=url, start=info["start_exact"],
                     end=info["end_exact"], recorded=info["duration"], segments=info["segments"],
                     truncated=info["truncated"])
        log.info("Smart recording #%d ready: %s (%d segments, %.1fs)", rec["number"], url, info["segments"],
                 info["duration"])

    def _update(self, rec, **fields):
        with self.lock:
            rec.update(fields)
        self.publish()
