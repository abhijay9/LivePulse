# Processor

The processor follows a live **HLS variant playlist** - typically the
[ingestor](../ingestor/README.md)'s output - downloads it segment after
segment, prepends the init segment to every fMP4 media segment so it decodes
on its own, and scores the frames with Google's
[UVQ 1.5](https://github.com/google/uvq) no-reference quality model. A
**real-time web UI** charts every frame's score as soon as it is computed.
It runs as a Docker service.

```bash
docker build -t livepulse-processor processor/
docker run -d --gpus all -p 8000:8000 -v lp-engines:/var/cache/livepulse livepulse-processor \
    --input_url http://<ingestor-host>:8080/cam1/index.m3u8
# open http://<host>:8000/
```

## GPU or CPU

`--device auto` (the default) uses the GPU whenever one is usable - CUDA
visible and TensorRT installed - and otherwise falls back to the CPU:

| | GPU | CPU |
|---|---|---|
| runtime | TensorRT (FP32 engine), or PyTorch CUDA where TensorRT can't run | ONNX Runtime |
| default `--fps` | **5** | **1** |
| default batch | 8 frames (PyTorch CUDA: 4) | 1 frame |
| measured, 6 s 1440p segment | 31 frames in ~1.7 s (RTX 4060) | 6-8 frames in ~2.5 s (Ryzen 7 7700) |

- In Docker the GPU is only visible with `--gpus all` (or a Compose
  `deploy.resources` GPU reservation) and the NVIDIA Container Toolkit on the
  host (built into Docker Desktop with WSL 2 on Windows). Without it the
  container logs `No usable GPU (...); using the CPU`.
- A TensorRT engine is specific to the GPU model and TensorRT version, so the
  first start on a GPU builds one from the ONNX model (a few minutes) and
  caches it in `/var/cache/livepulse`. Mount a volume there
  (`-v lp-engines:/var/cache/livepulse`) to build it only once. The web UI is
  up during the build and says so.
- FP16 engines are not used: UVQ's AggregationNet overflows FP16 and returns
  NaN (see [uvq_trt/README.md](uvq_trt/README.md)).
- **Fallback.** At startup one test frame runs through the model. If
  anything about the GPU fails - building or loading the engine (e.g. a GPU
  generation TensorRT doesn't support, or too little GPU memory) or the test
  frame - `--device auto` logs the cause and falls back to the CPU; with
  `--device gpu` the processor exits with the error instead.
- **Small GPUs.** The engine is built for batches of up to `--max_batch`
  frames (default 8, which needed about 3 GB of GPU memory to build on an
  RTX 4060). On GPUs with less memory use `--max_batch 4`, `2` or `1`;
  scoring stays the same (batch 2 matched batch 8 within 4e-4), only
  slightly slower. Cached engines are named by batch size, GPU model and
  TensorRT version, e.g. `uvq1p5_fp32_b8_nvidia-geforce-rtx-4060_trt10.16.1.11.engine`,
  so servers with different GPUs can share one cache volume.

**Running on other servers.** The same image runs on any x86-64 host. For
the GPU path it needs an NVIDIA GPU of the Turing generation or newer (RTX
20-50 series, T4, A10, A100, L4, H100, ...), a host driver for CUDA 12.8
(570 or later), and GPU access for containers: the NVIDIA Container Toolkit
on Linux, or Docker Desktop with WSL 2 on Windows (where the Linux container
uses the Windows driver through WSL 2's GPU support). Anything else - no
GPU, a non-NVIDIA GPU, a missing `--gpus all` - scores on the CPU. ARM hosts
need the image rebuilt for ARM.

**Supported GPUs.**

| GPUs | Backend | Compose |
|---|---|---|
| RTX 20 series and newer (RTX 20-50, GTX 16, T4, A10, L4, A100, H100) | TensorRT | `docker-compose.yml` |
| Older than the RTX 20 series: GTX 10 series, P40, P100 (tested on GTX 1080 Ti) | PyTorch CUDA | `+ docker-compose.older-gpu.yml` |
| Older than the RTX 20 series: GTX 900, Titan V, V100 | PyTorch CUDA (untested) | `+ docker-compose.older-gpu.yml` |

**What `--fps` means.** UVQ samples `--fps` frames **per second of video**
(with FFmpeg's `fps` filter), so `--fps 5` is every 5th frame of a 25 fps
stream, every 6th of 30 fps and every 10th of 50 fps. Scoring time grows
with it: about 25 ms per frame on an RTX 4060 (after decoding), about 0.35 s
per frame on a Ryzen 7 7700 CPU.

## How segments are scored

1. The playlist is polled and new segments are downloaded in order, starting
   three segments behind the live edge (`--live_edge_segments`). A master
   playlist works too (the highest-bandwidth variant is used).
2. fMP4/CMAF: `init segment + media segment` is written to one file, which
   decodes on its own; TS segments are used as they are.
3. FFmpeg decodes it with UVQ's own pipeline (`fps` sampling, bicubic scale
   to 1920x1080, RGB), and the frames go to TensorRT / ONNX Runtime in
   batches. Unlike UVQ's `uvq_inference.py`, nothing is padded: UVQ rounds a
   video up to whole seconds with black frames, which would drag live scores
   down (and for fMP4 segments that keep stream timestamps, ffprobe reports a
   duration counted from 0, e.g. 12.15 s for a 6.1 s segment). Only frames
   FFmpeg actually produces are scored.
4. Each batch's scores go to the web UI immediately; the segment's summary
   (mean, min) follows when it is done.

If scoring falls behind (more than `--max_backlog` segments waiting, default
3), the oldest waiting segments are skipped so the scores stay live; they are
counted and logged.

**When the stream stops and starts again.** The processor is a long-running
service for one stream URL; it does not exit when the stream ends.

- Before the stream exists (playlist 404) it keeps retrying; the UI shows
  *Waiting for stream*.
- An ended playlist (`#EXT-X-ENDLIST`, written when the ingestor stops) means
  the stream stopped: the processor scores no further segments - and none of
  an already-ended playlist it finds at startup - and waits; the UI shows
  *Stream ended – waiting*.
- When the stream comes back - the playlist is live again, its media
  sequence starts over, or the segment last scored is no longer at its
  position (a restarted ingestor) - it logs *The stream restarted* and
  follows the new stream from its live edge.
- Unreachable-playlist warnings are logged at most once a minute.

`--exit_on_endlist` restores "score the ended playlist from the start, then
exit", for VOD playlists and tests.

Each frame gets a wall-clock time: from `EXT-X-PROGRAM-DATE-TIME` when the
playlist has it, otherwise estimated from when the segment appeared in the
playlist (a live segment is listed right after it ends).

## Web UI

`http://<host>:8000/` (`--http_port`):

- tiles: latest frame score, latest segment mean, mean and minimum over the
  selected window, delay from a segment appearing in the playlist to its
  score, and segment counts (scored / skipped / errors / backlog);
- a live line chart of every frame's score with a crosshair tooltip (time,
  score, segment), a 1 min / 5 min / 15 min / 1 h window or a
  [custom range](#custom-time-ranges) of up to 30 days, a **Scale 1-5**
  (absolute, with the `--low_score` threshold line) or **Fit to data** (to
  see small changes) axis, and Follow live;
- a table of the 15 most recent segments with their duration (ms, from the
  playlist's `EXTINF`), frame count, mean and minimum, and the average
  duration of the segments listed;
- at the top, the stream's HLS URL as a browser reaches it
  (`--public_hls_base` + the playlist name; hover to see the URL the
  processor reads, e.g. `http://ingestor-cam1/cam1/index.m3u8`), and a
  **Machine hostname or IP** box that sets the host of that URL and of the
  recordings' playback links (see [Smart recording](#smart-recording)).

Scores are pushed with Server-Sent Events as each inference batch finishes
(8 frames on the GPU, every frame on the CPU), so the chart moves within
milliseconds of a score existing. The page has no external dependencies and
follows the system light/dark theme. URL parameters set the initial view,
e.g. `/?window=900&scale=fit` or `/?duration_length=3d` for a wall display.

| endpoint | |
|---|---|
| `GET /` | the page |
| `GET /api/state?window=600` | status + recent frames `[id, time, score, segment seq]` and segment summaries (JSON) |
| `GET /api/history?start=&end=&points=1500` | scores in [start, end] (epoch seconds, up to 31 days): frames, or buckets `[time, mean, min, max, frames]`, plus overall statistics |
| `GET /events` | Server-Sent Events stream of new frames, segments and status (resumes with `Last-Event-ID`) |
| `GET /healthz` | liveness |
| `GET /player?src=<recording URL>` | recording player page |
| `POST /api/recording/config` | `{"enabled", "threshold", "wait", "duration"}` -> smart-recording settings |

The browser keeps up to an hour of frames; the processor keeps
`--history_frames` (default 200,000) in memory, and with `--history_db`
every frame for `--history_days` (30) on disk.

### Custom time ranges

**Custom…** next to the window buttons shows any stretch of the last 30
days:

- **Duration length** (`duration_length`): a number with `s`, `m`, `h` or
  `d` - `3600s`, `60m`, `1h`, `3d` - from 10 s up to 30 days.
- **Duration end** (`duration_end`): a date and time in the browser's time
  zone; empty (or **Now**) = now, and the chart then keeps updating.
- The chart shows `[duration_end − duration_length, duration_end]`, and the
  window tile its mean, minimum and frame count. Smart-recording drops in
  the range are marked as usual.
- Short ranges show every frame. Longer ones show at most about one point
  per pixel: each the mean score of a bucket of frames (e.g. 4 min for 3
  days, 38 min for 30 days), with a shaded band from the bucket's minimum to
  its maximum, so short drops stay visible.
- In the URL: `/?duration_length=3d&duration_end=2026-11-29T12:00` (or an
  epoch time).

The scores come from the processor's **score history**: with
`--history_db FILE` (the compose file uses `/data/cam1_history.db` on the
`lp-data` volume) every frame's score is stored in a SQLite file, with
per-minute summaries so a 30-day range loads in well under a second, and
anything older than `--history_days` is deleted. It survives processor
restarts; on first start it imports the existing `--output` file
(`scores.jsonl`). 30 days at 1 frame/s (CPU) took 79 MB in a test; at
5 frames/s (GPU) expect about five times that, roughly 400 MB per stream. Without `--history_db`, custom
ranges only see the frames held in memory.

## Smart recording

When the quality drops, the processor has the ingestor save a fixed stretch
of the stream around the start of the drop - from the HLS segments already
in the ingestor's buffer, without re-capturing or re-encoding anything.
**[SMART_RECORDING.md](SMART_RECORDING.md) describes the algorithm in
detail, with diagrams.** In short:

- **Detection.** Frame scores (still every frame at `--fps`) are averaged
  over consecutive 2 s windows (`--rec_window`) that start at each segment's
  start. A window whose mean is more than **T** % below the *baseline* - the
  mean score of the preceding 30 s (`--rec_baseline`) - is a drop at **t0**,
  the window's first frame.
- **End of the drop.** That level is frozen; the drop ends at the first
  window whose mean is back at or above it, and only then can the next drop
  trigger, so one long drop makes one recording. Windows during a drop are
  kept out of the baseline.
- **Recording.** At t0 + **M** the processor asks the ingestor
  (`POST /api/recordings`, see [ingestor](../ingestor/README.md#recordings-smart-recording))
  for **[t0 + M − N, t0 + M]** - N − M seconds before the drop and M after
  it. The ingestor lists the buffered segments overlapping that window
  (whole segments) in a VOD playlist `index_<start>_<end>.m3u8` next to the
  live one and keeps them for the recording's lifetime. N is limited by the
  ingestor's buffer (60 s by default), and recordings need the ingestor's
  local webroot (no cloud upload yet).

| option | default | |
|---|---|---|
| `--rec_threshold T` | `10` | a window mean more than T % below the baseline is a drop (also set in the UI, 1-90) |
| `--rec_wait M` | `10` | record up to M seconds after t0 (also set in the UI, 0-600) |
| `--rec_duration N` | `30` | record N seconds, ending at t0 + M (also set in the UI, 1-3600) |
| `--rec_window S` | `2` | length of the consecutive windows whose mean is compared with the baseline (drop start and end) |
| `--rec_baseline S` | `30` | baseline = mean score of the frames in the preceding S seconds |
| `--no_recording` | off | start with smart recording off (can be turned on in the UI) |
| `--ingestor_api_url URL` | `<scheme>://<host of --input_url>/api` | the ingestor's control API |
| `--public_hls_base URL` | folder of `--input_url` | browser-facing URL of the stream folder, for recording links |

In the web UI the **Smart recording** section sets T, M and N (and turns
recording on or off) at runtime, and lists the recordings with their drop,
recorded window and a *Play* link. On the chart each drop is a dashed line
at t0 with the recording's number as a link under the axis; it opens
`/player`, which shows the recording's URL (with a Copy button) above an
hls.js player.

The links point to the ingestor's Nginx as the browser reaches it
(`--public_hls_base`). With Docker Compose the processor reads
`http://ingestor-cam1/...`, which only containers can resolve, so the compose
file sets `--public_hls_base http://localhost:8080/cam1/`. The page fixes
the host for other machines:

- **Machine hostname or IP** box at the top of the page: a hostname or IP
  (`203.0.113.10`, `myvm.example.com`), optionally with a port
  (`myvm:8080`) or scheme (`https://cdn.example.com`), replaces the host of
  every recording link and of the stream URL at the top of the page. It is remembered in that browser, and the effective
  URL is shown next to it.
- Empty (the default): a `localhost` / `127.0.0.1` host is replaced with the
  host the page was opened from - right when the ingestor runs on the same
  machine as the processor, as with the compose file.

Tested on the CPU (1 fps, so 2 frames per 2 s window) with defaults
(T = 10 %, M = 10 s, N = 30 s) and a 2-minute SRT test pattern blurred
from 40-55 s and 85-95 s (UVQ about 3.0 -> 2.3): each blur gave exactly one
drop - window means 10.7 % and 17.6 % below the baseline (the first window
caught the blur's start in one of its two frames) - at t0 = 40 s and 86 s.
The recordings covered [t0 − 22 s, t0 + 14 s] (36 s: both window edges fell
inside segments, which are included whole) and [t0 − 20 s, t0 + 10 s]
(30 s), and play over HTTP from the ingestor.

## Output for the monitor

`--output scores.jsonl` appends one JSON line per segment, in the format the
[monitor](../monitor/README.md) reads:

```json
{"stream": "cam1", "segment": "seg_00000004.m4s", "seq": 3, "status": "ok",
 "start": "2026-11-07T20:52:01.120", "finished_at": "2026-11-07T20:52:07.120", "duration": 6.0,
 "scored_at": "2026-11-07T20:52:08.731", "model": "uvq1p5", "device": "gpu",
 "backend": "TensorRT on NVIDIA GeForce RTX 4060", "fps": 5, "uvq1p5_score": 4.6315,
 "per_frame_scores": [...], "frame_times": [...], "scoring_seconds": 1.63, "delay_seconds": 1.8}
```

`status` is `ok`, `skipped` or `error`.

## Options

| option | default | |
|---|---|---|
| `--input_url URL` | (required) | HLS variant playlist (a master playlist works too) |
| `--stream_id NAME` | from the URL (`.../cam1/index.m3u8` -> `cam1`) | name in the UI and output |
| `--device auto\|gpu\|cpu` | `auto` | GPU when usable (falls back to the CPU if the GPU fails at startup), else CPU; `gpu` exits if the GPU can't be used |
| `--gpu_backend auto\|tensorrt\|torch` | `auto` | on the GPU: TensorRT, falling back to PyTorch CUDA where TensorRT is missing or can't use the GPU (GPUs older than the RTX 20 series); `tensorrt` / `torch` use only that one |
| `--fps N` | 5 GPU / 1 CPU | frames sampled per second of video |
| `--max_batch N` | `8` | largest batch the TensorRT engine is built for; lower it for GPUs with little memory |
| `--batch_size N` | `--max_batch` GPU / 1 CPU | frames per inference call |
| `--threads N` | all cores | ONNX Runtime CPU threads |
| `--transpose auto\|on\|off` | `auto` | transpose portrait video before scoring |
| `--onnx FILE` | `/opt/livepulse/models/uvq1p5.onnx` in the image | UVQ 1.5 ONNX model |
| `--engine FILE` | built and cached | use this TensorRT engine instead |
| `--engine_cache_dir DIR` | `/var/cache/livepulse` in the image | where engines are built and cached |
| `--max_backlog N` | `3` | skip the oldest waiting segments beyond N (`0` = never skip) |
| `--live_edge_segments N` | `3` | start this many segments behind the live edge |
| `--http_port N` / `--http_host` | `8000` / `0.0.0.0` | web UI (`0` = off) |
| `--low_score X` | `3.0` | threshold line in the UI |
| `--output FILE` | none | JSON-lines per segment, for the monitor |
| `--history_frames N` | `200000` | frames kept in memory for the UI |
| `--history_db FILE` | none | SQLite file keeping every frame's score for custom time ranges, e.g. `/data/cam1_history.db` |
| `--history_days D` | `30` | days of scores kept in `--history_db` (`0` = keep everything) |
| `--max_segments N` | `0` | stop after N scored segments (testing) |
| `--exit_on_endlist` | off | score an ended playlist from the start and exit, instead of waiting for the stream to restart |
| `--rec_threshold T` | `10` | smart recording: trigger when a window's mean score is T % below the baseline (also set in the UI) |
| `--rec_wait M` | `10` | record up to M seconds after the drop (also set in the UI) |
| `--rec_duration N` | `30` | record N seconds, ending at t0 + M (also set in the UI) |
| `--rec_baseline S` | `30` | baseline = mean score of the preceding S seconds |
| `--rec_window S` | `2` | length of the consecutive windows whose mean is compared with the baseline (drop start and end) |
| `--no_recording` | off | start with smart recording off (can be turned on in the UI) |
| `--ingestor_api_url URL` | `<scheme>://<host of --input_url>/api` | the ingestor's control API |
| `--public_hls_base URL` | folder of `--input_url` | browser-facing URL of the stream folder, for recording links |

## The image

`processor/Dockerfile` installs FFmpeg, PyTorch 2.8 (CUDA 12.8 build),
TensorRT 10 and ONNX Runtime, clones Google's UVQ at the pinned revision and
exports the ONNX model at build time (verified against PyTorch UVQ by
`uvq_trt/export_onnx.py`). The CUDA build also runs on CPU-only hosts; for a
much smaller CPU-only image:

```bash
docker build -t livepulse-processor:cpu \
    --build-arg TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu --build-arg WITH_TENSORRT=0 processor/
```

## Without Docker

```bash
pip install -r processor/uvq_trt/requirements.txt   # plus tensorrt-cu12 and CUDA torch for the GPU
processor/uvq_trt/fetch_uvq.sh && python3 processor/uvq_trt/export_onnx.py -o processor/uvq_trt/uvq1p5.onnx
python3 processor/lp_processor.py --input_url http://localhost:8080/cam1/index.m3u8
```

Engines are then cached in `processor/uvq_trt/engines/`.

`uvq_trt/` also has the stand-alone tools: `uvq_trt_inference.py` scores
video files, `export_onnx.py` / `build_engine.py` make the models - see
[uvq_trt/README.md](uvq_trt/README.md).
