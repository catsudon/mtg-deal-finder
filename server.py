#!/usr/bin/env python3
"""
mtgdeal webapp — python3 server.py  แล้วเปิด http://localhost:8787
ใช้แค่ stdlib; ดึงราคาฝั่ง server (เว็บร้านไม่เปิด CORS ให้ browser เรียกตรง)
"""
import argparse
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import importlib.util

_spec = importlib.util.spec_from_file_location(
    "mtgdeal_api_fetch", os.path.join(os.path.dirname(os.path.abspath(__file__)), "api", "fetch.py"))
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
api_fetch = _mod.run  # same code Vercel runs (incl. Cache-Control headers)

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "public")
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".ico": "image/x-icon"}


class Handler(BaseHTTPRequestHandler):
    server_version = "mtgdeal/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("  %s %s\n" % (self.command, self.path))

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/fetch":
            _mod.respond(self, *api_fetch(self.path))
            return
        if path == "/":
            path = "/index.html"
        full = os.path.normpath(os.path.join(STATIC, path.lstrip("/")))
        if not full.startswith(STATIC) or not os.path.isfile(full):
            self.send_error(404)
            return
        with open(full, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", TYPES.get(os.path.splitext(full)[1], "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path.split("?")[0] == "/api/fetch":
            _mod.respond(self, *_mod.STALE_PAGE)
        else:
            self.send_error(404)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8787)
    a = ap.parse_args()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"mtgdeal webapp → http://{'localhost' if a.host in ('127.0.0.1', '0.0.0.0') else a.host}:{a.port}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
