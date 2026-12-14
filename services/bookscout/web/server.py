#!/usr/bin/env python3
"""books-web: the book recommendations page at mo.lan/books (open on the LAN, no login).

    GET  /             the page
    GET  /api/list     {"books": [...]} newest first, each with its Audible UK or Amazon UK link
    POST /api/delete   {"id": ...}   reject one
    POST /api/restore  {"id": ...}   undo that

The data and its rules are in ../recs.py. Reached only through Caddy on the web box: an nftables
gate (nftables-booksweb.conf) drops every other source, and a write must carry the mo.lan Origin.
"""
import json, os, sys, urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "lib"))
sys.path.insert(0, str(HERE.parent))
import errlog
import recs

PORT = int(os.environ.get("BOOKS_WEB_PORT", "8037"))
ORIGINS = {"https://mo.lan", "http://127.0.0.1:%d" % PORT, "http://localhost:%d" % PORT}


class H(BaseHTTPRequestHandler):
    server_version = "books-web"

    def log_message(self, fmt, *a):          # journald gets requests at info, errors via errlog
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % a))

    def send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                return self.send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
            if path == "/icon.svg":
                return self.send(200, (HERE / "icon.svg").read_bytes(), "image/svg+xml")
            if path == "/api/list":
                return self.send(200, {"books": recs.state()[0]})
            return self.send(404, {"error": "not found"})
        except Exception as e:
            errlog.err("books-web GET %s" % path, e, trace=True)
            return self.send(500, {"error": "%s: %s" % (type(e).__name__, e)})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        # A write from another origin is refused, so no other site can delete on his behalf.
        if self.headers.get("Origin") not in ORIGINS:
            return self.send(403, {"error": "bad origin"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}") if n else {}
            if path in ("/api/delete", "/api/restore"):
                try:
                    recs.mark(path.rsplit("/", 1)[1], str(req.get("id") or ""))
                except KeyError:
                    return self.send(404, {"error": "no such recommendation"})
                return self.send(200, {"ok": True})
            return self.send(404, {"error": "not found"})
        except Exception as e:
            errlog.err("books-web POST %s" % path, e, trace=True)
            return self.send(500, {"error": "%s: %s" % (type(e).__name__, e)})


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    print("books-web on :%d, store %s" % (PORT, recs.STORE), flush=True)
    srv.serve_forever()
