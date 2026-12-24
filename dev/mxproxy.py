#!/usr/bin/env python3
"""Dev-harness outage simulator: a local HTTP forwarder to the homeserver that fails every request while
<root>/block exists. usage: mxproxy.py <upstream-base-url> <port> <blockfile>   (V7.8 only)"""
import sys
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UP, PORT, BLOCK = sys.argv[1].rstrip("/"), int(sys.argv[2]), sys.argv[3]
import os


class H(BaseHTTPRequestHandler):
    def handle_any(self):
        if os.path.exists(BLOCK):
            self.close_connection = True
            self.connection.close()
            return
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else None
        req = urllib.request.Request(UP + self.path, data=body, method=self.command,
                                     headers={k: v for k, v in self.headers.items() if k.lower() not in ("host", "content-length")})
        try:
            r = urllib.request.urlopen(req, timeout=60)
            code, data = r.status, r.read()
        except urllib.error.HTTPError as e:
            code, data = e.code, e.read()
        except OSError:
            code, data = 502, b"{}"
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PUT = do_DELETE = handle_any

    def log_message(self, *a):
        pass


ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
