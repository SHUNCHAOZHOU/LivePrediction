import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .public import public_predictions

def make_server(store, host="127.0.0.1", port=8765):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlparse(self.path)
            if url.path == "/":
                body = Path(__file__).with_name("dashboard.html").read_bytes()
                content_type = "text/html; charset=utf-8"
            elif url.path == "/api/stats":
                body = json.dumps(store.report(), allow_nan=False).encode()
                content_type = "application/json; charset=utf-8"
            elif url.path == "/api/predictions":
                try:
                    limit = min(500, max(1, int(parse_qs(url.query).get("limit", ["100"])[0])))
                except ValueError:
                    self.send_error(400, "Invalid limit")
                    return
                rows = public_predictions(store, limit)
                body = json.dumps(rows, ensure_ascii=False, allow_nan=False).encode()
                content_type = "application/json; charset=utf-8"
            elif url.path == "/healthz":
                body, content_type = b'{"ok":true}', "application/json"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    return ThreadingHTTPServer((host, port), Handler)
