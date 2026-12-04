"""A stand-in billing vendor for the LocalStack run, reachable from the Lambda containers.

Usage: python3 vendor_stub_server.py PORT HOST
HOST is the Docker bridge address (172.17.0.1 by default on Linux), so that the
Lambda containers reach the server and nothing outside the machine does.

POST /v1/subscriptions/<vendor_id>/cancel answers the status that modes.json,
next to this file, sets for that vendor_id, 503 by default. Every request is
appended to requests.log next to this file. run_localstack.py writes the one
and reads the other.
"""

import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).parent
MODES = HERE / "modes.json"
LOG = HERE / "requests.log"


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        parts = self.path.strip("/").split("/")
        vendor_id = parts[2] if len(parts) == 4 and parts[0] == "v1" and parts[3] == "cancel" else None
        modes = json.loads(MODES.read_text()) if MODES.exists() else {}
        status = int(modes.get(vendor_id, 503))
        with LOG.open("a") as log:
            log.write(json.dumps({"t": round(time.time(), 1), "vendor_id": vendor_id, "status": status}) + "\n")
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer((sys.argv[2], int(sys.argv[1])), Handler).serve_forever()
