"""Small control API of the ingestor (behind the container's Nginx at /api/).

  POST /api/recordings   {"start": epoch, "end": epoch, "meta": {...}}  -> recording playlist
  GET  /api/recordings   all recordings
  GET  /api/status       stream folder, playlist, buffer window
"""

import http.server
import json
import logging
import threading
import urllib.parse

from recordings import RecordingError

log = logging.getLogger("ingestor")


def serve(manager, output, args, host, port):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def reply(self, status, obj):
            body = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path.rstrip("/")
            if path == "/api/recordings":
                self.reply(200, {"recordings": manager.list()})
            elif path == "/api/status":
                window = output.window()
                self.reply(200, {
                    "stream_id": args.stream_id, "playlist": args.playlist_name,
                    "recordings_supported": manager.supported,
                    "buffer": {"segments": len(window),
                               "start": window[0].pdt if window else None,
                               "end": window[-1].pdt + window[-1].duration if window else None,
                               "seconds": round(sum(s.duration for s in window), 3)},
                })
            else:
                self.reply(404, {"error": "not found"})

        def do_POST(self):
            if urllib.parse.urlparse(self.path).path.rstrip("/") != "/api/recordings":
                self.reply(404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                req = json.loads(self.rfile.read(length) or b"{}")
                info = manager.create(float(req["start"]), float(req["end"]), req.get("meta"))
                self.reply(200, info)
            except RecordingError as e:
                self.reply(e.status, {"error": str(e)})
            except (KeyError, ValueError, TypeError) as e:
                self.reply(400, {"error": f"bad request: {e}"})
            except Exception as e:  # report, don't kill the API thread
                log.exception("Recording request failed")
                self.reply(500, {"error": str(e)})

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="api", daemon=True).start()
    log.info("Control API on http://%s:%d/api/", host, port)
    return server
