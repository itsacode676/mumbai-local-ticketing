"""Minimal webhook receiver for Grafana alert notifications (proves delivery at the demo).
Prints one compact line per alert to stdout:  docker compose logs -f alert-sink
GET /alerts returns the last 50 notifications as JSON."""
import json
from collections import deque
from http.server import BaseHTTPRequestHandler, HTTPServer

LAST = deque(maxlen=50)


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        for a in body.get("alerts", []):
            line = {"status": a.get("status"), "alert": a.get("labels", {}).get("alertname"),
                    "severity": a.get("labels", {}).get("severity"),
                    "summary": a.get("annotations", {}).get("summary"),
                    "startsAt": a.get("startsAt")}
            LAST.appendleft(line)
            print(("🔔 " if line["status"] == "firing" else "✅ ") + json.dumps(line, ensure_ascii=False), flush=True)
        self.send_response(200); self.end_headers()

    def do_GET(self):
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(json.dumps(list(LAST), ensure_ascii=False, indent=1).encode())

    def log_message(self, *a):
        pass


HTTPServer(("0.0.0.0", 8080), H).serve_forever()
