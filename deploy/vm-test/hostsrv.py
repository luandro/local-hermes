#!/usr/bin/env python3
"""Tiny host-side result sink for the HERMES-02 VM test.

The guest cannot share files with the host reliably (the Debian cloud kernel may lack 9p),
so it POSTs its result.json here over QEMU SLIRP networking (host reachable at 10.0.2.2).
On POST /result the body is written to <out>/result.json and <out>/.done is touched.
GET /health -> 200 ok (liveness for run.sh).
"""
import http.server
import os
import sys
import threading

OUT = sys.argv[1]
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8088
os.makedirs(OUT, exist_ok=True)


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body=b"ok"):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._send(200)
        else:
            self._send(404, b"no")

    def do_POST(self):
        if self.path != "/result":
            self._send(404, b"no")
            return
        n = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(n)
        with open(os.path.join(OUT, "result.json"), "wb") as f:
            f.write(body)
        open(os.path.join(OUT, ".done"), "w").close()
        self._send(200, b"saved")


if __name__ == "__main__":
    http.server.ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()