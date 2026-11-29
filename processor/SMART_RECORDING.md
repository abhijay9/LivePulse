# Smart recording

When the quality of a live stream drops, the processor has the ingestor save
a fixed stretch of the stream **around the moment the drop started** - some
seconds before it and some after - so you can see what the stream looked
like going into the problem. The recording is made from the HLS segments
already in the ingestor's buffer: nothing is re-captured, copied or
re-encoded.

This document describes the algorithm. The options are summarized in the
[processor README](README.md#smart-recording); the ingestor side is in the
[ingestor README](../ingestor/README.md#recordings-smart-recording).

- [Overview](#overview)
- [1. Scoring: every frame, at --fps](#1-scoring-every-frame-at---fps)
- [2. Windows: averaging the scores](#2-windows-averaging-the-scores)
- [3. Detecting a drop](#3-detecting-a-drop)
- [4. The end of a drop and re-arming](#4-the-end-of-a-drop-and-re-arming)
- [5. Making the recording](#5-making-the-recording)
- [6. Timing](#6-timing)
- [7. Configuration](#7-configuration)
- [8. Edge cases](#8-edge-cases)
- [9. Tested](#9-tested)

## Overview

```mermaid
sequenceDiagram
    participant I as Ingestor
    participant P as Processor
    participant B as Browser
    I->>I: publish segments (EXT-X-PROGRAM-DATE-TIME = wall clock)
    P->>I: poll playlist, download segment
    P->>P: score frames at --fps, average them per window
    P->>P: window mean > T % below the 30 s baseline: drop at t0
    P-->>B: drop marker on the chart (status "waiting")
    Note over P: sleep until t0 + M
    P->>I: POST /api/recordings {start: t0+M-N, end: t0+M}
    I->>I: wait until the segment containing t0+M is published
    I->>I: write index_<start>_<end>.m3u8 listing the buffered segments, keep them
    I-->>P: playlist name, exact window, segment count
    P-->>B: recording "ready" with a Play link
    B->>I: play the recording (hls.js), served by the ingestor's Nginx
```

The pieces, in the order a frame passes through them:

| step | where | |
|---|---|---|
| scoring | `scorer.py`, `lp_processor.py` | every sampled frame gets a UVQ score and a wall-clock time |
| windows | `smart_recording.py` (`on_frame`, `begin_segment`, `end_segment`) | frames are grouped into consecutive windows of `--rec_window` seconds |
| detection | `smart_recording.py` (`_close_window`) | each complete window's mean is compared with the baseline / trigger level |
| recording | `smart_recording.py` (`trigger`, `_record`) | at t0 + M the ingestor is asked for [t0 + M − N, t0 + M] |
| playlist | `ingestor/recordings.py` (`create`) | the ingestor lists the buffered segments of that window in a VOD playlist |

## 1. Scoring: every frame, at --fps

Smart recording doesn't change how the stream is scored. The processor
samples `--fps` frames per second of video (5 on the GPU, 1 on the CPU by
default) and scores **every** sampled frame. Each frame gets the time

```
t = segment's EXT-X-PROGRAM-DATE-TIME + frame index / fps
```

The date-time is written by the ingestor, so all times below - t0, the
baseline, the recording window - are on the **ingestor's clock**. Each batch
of scores goes to the chart and to the smart recorder as soon as it exists.

## 2. Windows: averaging the scores

A single frame is a noisy measurement, so the detector doesn't look at frames
one by one. It groups them into **consecutive, non-overlapping windows** of
`--rec_window` seconds (default **2 s**) and works with each window's
**mean** score - a plain average of the window's frames, not a moving
average.

The windows start at **each segment's start**:

```
segment k  (6.0 s, 5 fps = 30 frames)                    segment k+1
|----------------------------------------------------|---------------------
| window 0           | window 1          | window 2  | window 0  ...
| 10 frames, 2.0 s   | 10 frames, 2.0 s  | 10 frames | 
^ PDT of segment k                                   ^ PDT of segment k+1
```

so a segment's windows are all complete - and evaluated - as soon as that
segment is scored. (Windows aligned to the clock instead would straddle
segment boundaries, and the last window of each segment would have to wait
for the next segment, delaying detection by a whole segment.)

A segment that isn't a whole number of windows long gets
`round(duration / window)` windows, the last one stretched or shortened:

| segment | windows (`--rec_window 2`) | frames per window at 5 fps |
|---|---|---|
| 6.00 s | 2.0 + 2.0 + 2.0 s | 10, 10, 10 |
| 6.04 s | 2.0 + 2.0 + 2.04 s | 10, 10, 11 |
| 6.00 s at 1 fps (CPU) | 2.0 + 2.0 + 2.0 s | 2, 2, 2 |

How much a single bad frame matters therefore depends on the window. With
*n* frames per window, one bad frame among normal ones has to be *n* x T %
below the baseline to pull the window mean down by T % on its own:

| | frames per window | one bad frame alone triggers if it is below the baseline by |
|---|---|---|
| GPU, 5 fps, 2 s windows | 10 | 100 % (T = 10 %) - impossible: single frames never trigger |
| CPU, 1 fps, 2 s windows | 2 | 20 % |
| GPU, 5 fps, `--rec_window 1` | 5 | 50 % |

A real drop - a stretch of bad frames - fills whole windows and triggers
within one window.

## 3. Detecting a drop

**Baseline.** The mean score of the individual frames in the preceding
`--rec_baseline` seconds (default **30 s**), counted back from the first
frame of the window being evaluated. Only frames from windows judged normal
are in it: windows during a drop are kept out (section 4), so a long drop
can't drag the baseline down and hide itself. At least 5 frames are needed
before anything can trigger.

**Trigger.** When a window is complete and the detector is *armed*:

```
level = baseline x (1 − T / 100)          T = --rec_threshold, default 10 %
window mean < level   ->  drop
```

The drop's time **t0** is the time of the window's first frame. The detector
then *disarms*, freezes `trigger_level = level`, and starts the recording
(section 5). The triggering window is not added to the baseline.

```
window
mean    |<------ baseline: frames of the preceding 30 s ------>|
 4.6    ●   ●   ●   ●   ●   ●   ●   ●   ●   ●   ●   ●   ●   ●                       ●   ●   ●
 4.14 ┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄  level = 4.6 x 0.9
 2.3                                                            ●   ●   ●   ●   ●
      ──────────────────────────────────────────────────────────┬───────────────────┬────────> t
                                                                t0                  recovery
                                                 first window mean < 4.14:   first window mean >= 4.14:
                                                 drop, detector disarms,     drop over, detector
                                                 trigger_level = 4.14        re-armed
      (each ● is one 2 s window's mean score)
```

If smart recording is turned off (in the UI or with `--no_recording`), the
baseline is still kept up to date, but nothing triggers.

## 4. The end of a drop and re-arming

After a trigger, every complete window is compared with the **frozen**
`trigger_level` - not with a new baseline:

```mermaid
stateDiagram-v2
    direction LR
    [*] --> Armed
    Armed --> Armed: window mean ≥ level<br/>(or < 5 baseline frames,<br/>or recording off)<br/>→ add window to baseline
    Armed --> Disarmed: window mean < level<br/>→ t0 = window start,<br/>trigger_level = level,<br/>start recording
    Disarmed --> Disarmed: window mean < trigger_level<br/>→ still degraded, not added to baseline
    Disarmed --> Armed: window mean ≥ trigger_level<br/>→ drop over, add window to baseline
```

- The **degradation period** lasts from t0 until the first window whose mean
  is back at or above `trigger_level`. Only then can another drop trigger,
  so **one long drop makes one recording**, however long it lasts.
- Re-arming depends only on the scores, never on the recording: a drop
  shorter than M re-arms before its recording has even been requested, and a
  drop longer than the recording keeps the detector disarmed after the
  recording is done.
- Because the comparison is against the frozen level, the detector re-arms
  correctly even after a drop longer than `--rec_baseline`, when no baseline
  frames are left.
- A stream that recovers only partway - stays below `trigger_level` - stays
  in the same degradation period: a further drop on top of it makes no new
  recording.

## 5. Making the recording

The recording is a **fixed window around t0**, independent of how long the
drop lasts:

```
                        N = --rec_duration (30 s)
            |<────────────────────────────────────────────>|
            |<──────────── N − M (20 s) ──────────>|<─ M ─>|        M = --rec_wait (10 s)
  ──────────┼──────────────────────────────────────┼───────┼────────────> t
         t0 + M − N                                t0    t0 + M
            requested window: before the drop ...   ... and after it
```

1. `trigger` records the drop (number, t0, window mean, baseline, drop %,
   and the T / M / N in effect) with status `waiting`, and a thread
   `_record` sleeps until **t0 + M**.
2. At t0 + M it sends `POST /api/recordings {"start": t0+M−N, "end": t0+M}`
   to the ingestor (status `recording`).
3. The ingestor **waits until the segment containing t0 + M is published**
   (at most twice the longest segment + 10 s; if the stream stalls it records
   what exists).
4. It takes **every buffered segment overlapping the window** - whole
   segments, so a window edge inside a segment includes that segment:

   ```
   buffered:   | seg 7 | seg 8 | seg 9 | seg 10 | seg 11 | seg 12 | seg 13 |
   requested:      [ t0+M−N ─────────────────────────────── t0+M ]
   recorded:   | seg 7 | seg 8 | seg 9 | seg 10 | seg 11 | seg 12 |
               └─ starts at seg 7's start      ends at seg 12's end ─┘
   ```

   If the window starts before the oldest buffered segment, the recording
   starts there and is marked `truncated`; if nothing overlaps, HTTP 409.
5. It writes `index_<start>_<end>.m3u8` next to the live playlist - a VOD
   playlist with the segments' `EXT-X-MAP`, date-times and discontinuities,
   named by the actual (segment-aligned) start and end - and **pins** those
   segments, so they survive leaving the live window. They are deleted with
   the recording after `--recording_retention` (24 h) on the ingestor.
6. The processor marks the recording `ready` with its playback URL
   (`--public_hls_base` + playlist name), or `failed` with the error. The
   web UI rewrites the URL's host for the viewer's browser: from the
   **Machine hostname or IP** box at the top of the page, or, when that's
   empty, a `localhost` host becomes the host the page was opened from.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> waiting: drop at t0
    waiting --> recording: t0 + M reached
    recording --> ready: ingestor wrote the playlist
    recording --> failed: ingestor error / unreachable
```

In the web UI each drop is a dashed line at t0 on the chart with the
recording's number under the axis; the number and the *Play* link in the
Smart recording table open `/player`, which plays the recording with hls.js.

## 6. Timing

- **Detection delay.** A drop is seen once the segment containing it is
  downloaded and scored: roughly one segment plus the scoring time after it
  happens (about 8-11 s with 6 s segments). Windows don't add to that, since
  they close with their segment.
- **t0 resolution.** t0 is the first frame of the window that triggered, so
  it can be up to one window (2 s) before the drop's real start.
- **When the recording is made.** At t0 + M on the processor's clock. If the
  drop is detected later than that (M smaller than the detection delay), the
  recording is requested as soon as the drop is seen. Either way the
  ingestor waits for the segment containing t0 + M, so the window is right
  even if the processor's clock is a little ahead of the ingestor's.
- **Buffer limit.** The ingestor keeps only its live window
  (`--hls_list_size` x segment length, 60 s by default). When the request
  arrives at about t0 + M, the buffer reaches back to about t0 + M − 60 s, so
  N up to roughly 50 s works with the defaults; longer recordings need a
  larger `--hls_list_size` on the ingestor, otherwise they come back
  `truncated`.

## 7. Configuration

| option | default | in the UI | |
|---|---|---|---|
| `--rec_threshold T` | `10` | yes (1-90) | a window mean more than T % below the baseline is a drop |
| `--rec_wait M` | `10` | yes (0-600 s) | record up to M seconds after t0 |
| `--rec_duration N` | `30` | yes (1-3600 s) | record N seconds, ending at t0 + M |
| `--rec_window S` | `2` | no | length of the consecutive windows whose mean is compared (drop start and end) |
| `--rec_baseline S` | `30` | no | baseline = mean score of the frames in the preceding S seconds |
| `--no_recording` | off | on / off | start with smart recording off |
| `--ingestor_api_url URL` | `<scheme>://<host of --input_url>/api` | no | the ingestor's control API |
| `--public_hls_base URL` | folder of `--input_url` | no | browser-facing URL of the stream folder, for recording links |

Settings changed in the UI (`POST /api/recording/config`) apply from the next
window; a drop already triggered keeps the M and N it started with, and its
frozen `trigger_level`.

## 8. Edge cases

| situation | behaviour |
|---|---|
| stream starts | no trigger until the baseline has 5 frames |
| skipped segments (backlog) | their frames are missing; the baseline just has fewer frames |
| stream stops and restarts | frame times move forward; baseline frames older than `--rec_baseline` age out on their own |
| frame times go backwards (clock jump) | baseline, open window and detector state are reset |
| drop longer than `--rec_baseline` | one recording; re-arms when a window is back above the frozen `trigger_level` |
| two drops closer than M apart (with full recovery between) | two recordings whose windows overlap; they share segments on the ingestor |
| ingestor uploads to a bucket (`--cloud_upload_url`) | the ingestor answers 501: recording `failed` (recordings need its local webroot for now) |

## 9. Tested

**End to end** (processor on the CPU at 1 fps, ingestor with 6 s segments,
defaults T = 10 %, M = 10 s, N = 30 s, `--rec_window 2`): a 2-minute SRT
test pattern blurred from 40-55 s and from 85-95 s (UVQ about 3.0 -> 2.3).

| drop | t0 | window mean vs baseline | recorded | |
|---|---|---|---|---|
| #1 | 40 s | 2.69 vs 3.01 (−10.7 %) | t0 − 22 s ... t0 + 14 s (36 s, 6 segments) | the window held one blurred and one sharp frame; both window edges fell inside segments, included whole |
| #2 | 86 s | 2.51 vs 3.05 (−17.6 %) | t0 − 20 s ... t0 + 10 s (30 s, 5 segments) | segment-aligned |

One recording per blur, none in between, both playable over HTTP.

**Detector simulation** (frames fed through `begin_segment` / `on_frame` /
`end_segment` exactly as the processor does, defaults, 6 s and 6.04 s
segments, 5 fps and 1 fps):

- at 5 fps a single bad frame among 4.6s never triggers, even at 1.0 (the
  old per-frame rule triggered at 3.5); at 1 fps a single frame at 3.6
  (−22 %) does, as its 2-frame window is −11 %;
- a drop starting at 37.4 s triggers in the window starting at 36.0 s
  (mean 3.91, −15 %), so t0 = 36.0 s;
- recovering only to 4.0 (below the trigger level 4.14) keeps the same
  degradation period - a second dip on top of it makes no new recording;
- two drops with full recovery between them make two recordings, also when
  the first drop lasts 60 s (longer than the baseline);
- every drop is detected while its own segment is scored.
