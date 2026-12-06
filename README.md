# LivePulse

Live video monitoring: ingest live streams, assess their quality with
Google's [UVQ 1.5](https://github.com/google/uvq) no-reference model, and
track, alert on and export the results. Each part runs as an independent
microservice in its own container.

```
 live stream ──> ingestor (FFmpeg + Nginx) ──> HLS, fMP4 segments (bucket or Nginx)
                                                   │
                       processor (UVQ on GPU/CPU) <┘ ──> real-time web UI (per-frame chart)
                                   │
                                   └──> scores.jsonl ──> monitor ──> alerts, Prometheus/Grafana, Datadog
```

| folder | | status |
|---|---|---|
| [`ingestor/`](ingestor/README.md) | `lp_ingestor.py` + Dockerfile | **containerized.** One live stream per container (RTMP/SRT push, SRT pull, UDP/multicast MPEG-TS, HLS, DASH) -> HLS with fMP4 segments cut on GOP boundaries (or passed through), published to a GCS/S3 bucket or the container's Nginx |
| [`processor/`](processor/README.md) | `lp_processor.py` + Dockerfile | **containerized.** Follows an HLS variant playlist, scores every segment's frames with UVQ 1.5 on the GPU (TensorRT, 5 frames/s) or CPU (ONNX Runtime, 1 frame/s), and charts them live in a web UI; **[smart recording](processor/SMART_RECORDING.md)** saves the stretch of stream around each quality drop from the ingestor's HLS buffer (no re-encoding) and plays it in the browser; writes per-segment scores for the monitor |
| [`monitor/`](monitor/README.md) | `lp_monitor.py` | rolling statistics, low-quality and stale alerts, reports, Prometheus and DogStatsD export from the processor's scores. *To be containerized* |

## Quick start (one host)

```bash
docker compose up -d --build
# Send SRT to srt://<host>:9000
# View UVQ chart:  http://<host>:8000/
# Play HLS: http://<host>:8080/cam1/index.m3u8
```

On a host without an NVIDIA GPU (or without the NVIDIA Container Toolkit),
add the CPU override - otherwise Docker refuses to start the processor with
`could not select device driver "nvidia"`:

```bash
docker compose -f docker-compose.yml -f docker-compose.cpu.yml up -d --build
# or once per host:  echo COMPOSE_FILE=docker-compose.yml:docker-compose.cpu.yml > .env
```

GPUs older than the RTX 20 series (e.g. GTX 10 series): use `-f docker-compose.yml -f docker-compose.older-gpu.yml`
([supported GPUs](processor/README.md#gpu-or-cpu)).

[`docker-compose.yml`](docker-compose.yml) runs one ingestor and one
processor on the GPU; [`docker-compose.cpu.yml`](docker-compose.cpu.yml)
removes the GPU reservation and builds the much smaller CPU-only processor
image (the processor then scores 1 frame/s on the CPU). The services only talk over
HTTP (the processor reads the ingestor's playlist), so they can equally run
on different hosts or clusters - e.g. ingestors at the edge publishing to a
bucket, and processors on GPU nodes reading from it.

## Running on a cloud VM: open the ports

Cloud VMs block incoming traffic by default, so the ports LivePulse listens
on must be opened in the cloud firewall (GCP firewall rules, AWS security
groups, Azure network security groups):

| port | protocol | for | needed |
|---|---|---|---|
| ingest port, e.g. `9000` | **UDP** for SRT push, MPEG-TS over UDP / RTP | the encoder sending the live stream | push inputs |
| ingest port, e.g. `1935` | **TCP** for RTMP push | the encoder sending the live stream | push inputs |
| `8000` | TCP | the UVQ chart (web UI) in your browser | always |
| `8080` | TCP | the HLS stream and smart-recording playback (the chart's *Play* links load from the ingestor) | to play the stream or recordings |

- Open the ingest port that matches the stream's protocol. The compose file
  uses SRT on `9000/udp`; for RTMP, change the ingestor's `--input_url`,
  `--port` and `ports:` (`"1935:1935"`) and open `1935/tcp` instead. Pull
  inputs (SRT caller, HLS, DASH) connect out from the VM and need no
  incoming port.
- Restrict the sources: the ingest port to the encoder's IP, and 8000 / 8080
  to the addresses you view from - the web UI has no login.
- The stream URL at the top of the chart page and the recording *Play*
  links use the address you opened the UVQ chart with
  (the compose file's `--public_hls_base` says `localhost`, which the page
  replaces automatically). If the stream is reached under another name or
  IP, type it into the **Machine hostname or IP** box at the top of the
  chart page, or set `--public_hls_base` to the VM's external address, e.g.
  `http://203.0.113.10:8080/cam1/`.

Google Cloud (Compute Engine) - tag the VM and allow the ports for that tag:

```bash
gcloud compute instances add-tags <vm-name> --zone <zone> --tags livepulse
gcloud compute firewall-rules create livepulse-ingest --direction INGRESS \
    --allow udp:9000 --source-ranges <encoder-ip>/32 --target-tags livepulse
gcloud compute firewall-rules create livepulse-web --direction INGRESS \
    --allow tcp:8000,tcp:8080 --source-ranges <your-ip>/32 --target-tags livepulse
```

AWS (EC2) - add inbound rules to the instance's security group:

```bash
aws ec2 authorize-security-group-ingress --group-id <sg-id> --protocol udp --port 9000 --cidr <encoder-ip>/32
aws ec2 authorize-security-group-ingress --group-id <sg-id> --protocol tcp --port 8000 --cidr <your-ip>/32
aws ec2 authorize-security-group-ingress --group-id <sg-id> --protocol tcp --port 8080 --cidr <your-ip>/32
```

Azure - add rules to the VM's network security group:

```bash
az network nsg rule create -g <resource-group> --nsg-name <nsg> -n livepulse-ingest --priority 1000 \
    --protocol Udp --destination-port-ranges 9000 --source-address-prefixes <encoder-ip>/32
az network nsg rule create -g <resource-group> --nsg-name <nsg> -n livepulse-web --priority 1010 \
    --protocol Tcp --destination-port-ranges 8000 8080 --source-address-prefixes <your-ip>/32
```

Ports published by Docker (`ports:` in the compose file) bypass host
firewalls such as `ufw`, so on most VM images the cloud firewall is the one
that matters. Then send the stream to `srt://<vm-external-ip>:9000` and open
`http://<vm-external-ip>:8000/`.

See [ingestor/README.md](ingestor/README.md) and
[processor/README.md](processor/README.md) for all options.
