"""Smart-recording support in the ingestor: recording playlists over the HLS buffer.

A recording is just another playlist in the stream folder, listing buffered
segments by name - nothing is copied or re-encoded:

    <playlist stem>_<start epoch>_<end epoch>.m3u8    e.g. index_1794097799_1794097829.m3u8

`create(start, end)` waits until the segment containing `end` has been
published, then lists every segment of the live playlist's window that
overlaps [start, end] - whole segments, clipped to what the buffer still
holds. Segments (and init segments) used by a recording are kept when they
leave the live window, until the recording expires (--recording_retention).
"""

import json
import logging
import math
import os
import re
import tempfile
import threading
import time

from hls_output import PLAYLIST_CACHE, LocalPublisher, render_segments

log = logging.getLogger("ingestor")
EPSILON = 0.05  # seconds of overlap that don't count (rounding of EXTINF / date-times)
INDEX = ".recordings.json"


class RecordingError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class RecordingManager:
    def __init__(self, output, retention):
        self.output = output
        self.publisher = output.publisher
        self.retention = retention
        self.stem = os.path.splitext(output.playlist_name)[0]
        self.name_re = re.compile(rf"^{re.escape(self.stem)}_(\d+)_(\d+)\.m3u8$")
        self.lock = threading.Lock()
        self.recordings = {}  # playlist name -> dict
        self.supported = isinstance(self.publisher, LocalPublisher)
        output.is_pinned = self.is_pinned

    # -- pins -----------------------------------------------------------------
    def is_pinned(self, name):
        with self.lock:
            return any(name in r["files"] for r in self.recordings.values())

    def pinned_files(self):
        with self.lock:
            files = set(self.recordings)
            for r in self.recordings.values():
                files |= r["files"]
            return files | {INDEX}

    # -- persistence (local webroot only) -------------------------------------
    def load_existing(self):
        """Re-registers recordings of earlier runs, so their segments survive the startup cleanup."""
        if not self.supported:
            return
        meta = {}
        try:
            with open(os.path.join(self.publisher.root, INDEX)) as f:
                meta = {r["playlist"]: r for r in json.load(f)}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        for entry in os.scandir(self.publisher.root):
            m = self.name_re.match(entry.name)
            if not m:
                continue
            files = set()
            with open(entry.path) as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("#EXT-X-MAP:"):
                        files.add(line.split('URI="', 1)[1].split('"', 1)[0])
                    elif line and not line.startswith("#"):
                        files.add(line)
            info = meta.get(entry.name, {})
            info.update(playlist=entry.name, start=int(m.group(1)), end=int(m.group(2)),
                        created=info.get("created", entry.stat().st_mtime))
            self.recordings[entry.name] = dict(info, files=files)
        if self.recordings:
            log.info("Keeping %d recordings of earlier runs", len(self.recordings))

    def _save_index(self):
        with self.lock:
            data = [{k: v for k, v in r.items() if k != "files"} for r in self.recordings.values()]
        fd, tmp = tempfile.mkstemp(dir=self.output.tmpdir)
        with os.fdopen(fd, "w") as f:
            json.dump(sorted(data, key=lambda r: r["start"]), f, indent=1)
        self.publisher.put(INDEX, tmp, PLAYLIST_CACHE)
        os.remove(tmp)

    # -- API ------------------------------------------------------------------
    def list(self):
        with self.lock:
            return sorted(({k: v for k, v in r.items() if k != "files"} for r in self.recordings.values()),
                          key=lambda r: r["start"])

    def create(self, start, end, meta=None, wait_timeout=None):
        """Makes a recording playlist for [start, end] (epoch seconds); returns its description."""
        if not self.supported:
            raise RecordingError(501, "recordings need the local Nginx webroot (not --cloud_upload_url)")
        if not end > start:
            raise RecordingError(400, "end must be after start")
        # Wait until the segment containing `end` is fully published.
        window = self.output.window()
        longest = max((s.duration for s in window), default=10.0)
        deadline = time.time() + (wait_timeout if wait_timeout is not None else 2 * longest + 10)
        while not (window and window[-1].pdt + window[-1].duration >= end - EPSILON):
            if time.time() >= deadline:
                break  # the stream stalled: record what exists
            time.sleep(0.5)
            window = self.output.window()

        with self.output.lock:  # pin atomically with the window check, so nothing is deleted in between
            window = self.output.window()
            chosen = [s for s in window if s.pdt + s.duration > start + EPSILON and s.pdt < end - EPSILON]
            if not chosen:
                buffer = (f"{window[0].pdt:.0f}-{window[-1].pdt + window[-1].duration:.0f}" if window else "empty")
                raise RecordingError(409, f"no buffered segment overlaps {start:.0f}-{end:.0f} (buffer: {buffer})")
            rec_start = chosen[0].pdt
            rec_end = chosen[-1].pdt + chosen[-1].duration
            name = f"{self.stem}_{int(rec_start)}_{int(math.ceil(rec_end))}.m3u8"
            files = {s.name for s in chosen} | {s.init for s in chosen if s.init}
            info = {
                "playlist": name, "start": int(rec_start), "end": int(math.ceil(rec_end)),
                "start_exact": round(rec_start, 3), "end_exact": round(rec_end, 3),
                "requested": [round(start, 3), round(end, 3)],
                "duration": round(sum(s.duration for s in chosen), 3), "segments": len(chosen),
                "truncated": chosen[0].pdt > start + EPSILON, "created": time.time(), "meta": meta or {},
            }
            with self.lock:
                self.recordings[name] = dict(info, files=files)

        lines = ["#EXTM3U", f"#EXT-X-VERSION:{7 if any(s.init for s in chosen) else 3}",
                 f"#EXT-X-TARGETDURATION:{max(int(s.duration + 0.5) for s in chosen)}",
                 f"#EXT-X-MEDIA-SEQUENCE:{chosen[0].seq}", "#EXT-X-PLAYLIST-TYPE:VOD",
                 "#EXT-X-INDEPENDENT-SEGMENTS"]
        render_segments(chosen, lines, leading_discontinuity=False)
        lines.append("#EXT-X-ENDLIST")
        fd, tmp = tempfile.mkstemp(dir=self.output.tmpdir)
        with os.fdopen(fd, "w", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
        self.publisher.put(name, tmp, PLAYLIST_CACHE)
        os.remove(tmp)
        self._save_index()
        log.info("Recording %s: %d segments, %.1fs%s", name, len(chosen), info["duration"],
                 " (start clipped to the buffer)" if info["truncated"] else "")
        return info

    def expire(self):
        """Deletes recordings older than the retention time, and segments nothing uses any more."""
        if not self.retention:
            return
        cutoff = time.time() - self.retention
        with self.lock:
            old = [n for n, r in self.recordings.items() if r["created"] < cutoff]
            dropped = {n: self.recordings.pop(n) for n in old}
        if not dropped:
            return
        still_needed = self.output.buffered_names() | self.pinned_files()
        for name, r in dropped.items():
            self.publisher.delete(name)
            for f in r["files"] - still_needed:
                self.publisher.delete(f)
        self._save_index()
        log.info("Expired %d recordings", len(dropped))

    def run_expiry(self, stopping, every=60):
        while not stopping.wait(every):
            try:
                self.expire()
            except Exception as e:
                log.warning("Recording cleanup failed: %s", e)
