"""A local HTTP server that plays the billing vendor in tests."""

import threading
from collections import deque
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SLOW = "slow"  # answer only when the stub is closed, so the client times out
CLOSE = "close"  # close the connection without sending anything
GARBAGE = "garbage"  # send bytes that are not an HTTP status line

BODY = b'{"status": "ok"}'
# Answered when a request arrives after the script has run out.
UNEXPECTED = 599


@dataclass(frozen=True)
class Received:
    method: str
    path: str
    headers: dict
    body: bytes


class _Handler(BaseHTTPRequestHandler):
    def _handle(self):
        stub = self.server.stub
        length = int(self.headers.get("Content-Length") or 0)
        received = Received(
            method=self.command,
            path=self.path,
            headers={name.lower(): value for name, value in self.headers.items()},
            body=self.rfile.read(length),
        )
        step = stub.take_step(received)
        self.close_connection = True
        if step == CLOSE:
            return
        if step == GARBAGE:
            self.wfile.write(b"this is not http\r\n\r\n")
            return
        if step == SLOW:
            stub.released.wait(timeout=30)
            return
        status, location = step if isinstance(step, tuple) else (step, None)
        self.send_response(status)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", str(len(stub.body)))
        self.end_headers()
        self.wfile.write(stub.body)

    do_POST = do_GET = _handle

    def log_message(self, format, *args):
        pass


class VendorStub:
    """Answers each request with the next step of its script and records it.

    A step is a status code, a (status code, location) pair, or one of SLOW,
    CLOSE and GARBAGE. Each request is handled on its own thread and is
    recorded when it arrives, before it is answered. Leaving the with block
    waits for those threads, so the record is complete by then.

    body is what every answer with a status carries. A test can replace it.
    """

    def __init__(self, *steps):
        self.requests = []
        self.body = BODY
        self.released = threading.Event()
        self._steps = deque(steps)
        self._lock = threading.Lock()

    def answer(self, *steps):
        """Add steps to the end of the script."""
        with self._lock:
            self._steps.extend(steps)

    def take_step(self, received):
        with self._lock:
            self.requests.append(received)
            return self._steps.popleft() if self._steps else UNEXPECTED

    def __enter__(self):
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.stub = self
        # Not daemon threads: server_close() then waits for every handler.
        self._server.daemon_threads = False
        # A short poll interval, so that shutdown() returns at once.
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self._thread.start()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        return self

    def __exit__(self, *exc_info):
        self.released.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
