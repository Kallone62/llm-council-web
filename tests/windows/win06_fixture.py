"""Independent competing HTTP service for WIN-06; no network beyond loopback."""
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import socket
import sys


SETTINGS = {
    "profile": "free", "use_profile_models": True, "api_key_configured": False,
    "about": {"app_version": "1.1.0-beta.5", "engine_version": "0.53.0+eng31.1.cache1"},
}
UI = b'<html><div id="root">WIN06 foreign service</div></html>'


class ForeignServer(HTTPServer):
    def server_bind(self):
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # TCPServer.server_bind may set SO_REUSEADDR again; avoid that on Windows.
        self.allow_reuse_address = False
        super().server_bind()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/app/":
            body, content_type = UI, "text/html"
        elif self.path == "/api/settings":
            body, content_type = json.dumps(SETTINGS).encode(), "application/json"
        else:
            body, content_type = b'{"service":"WIN06 foreign"}', "application/json"
        with self.server.requests.open("a", encoding="utf-8") as log:
            log.write(self.path + "\n")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def make_server(port, requests):
    server = ForeignServer(("127.0.0.1", port), Handler)
    server.requests = Path(requests)
    return server


if __name__ == "__main__":
    with make_server(int(sys.argv[1]), sys.argv[2]) as server:
        print(f"WIN06 foreign listener ready: PID={os.getpid()} port={server.server_address[1]}", flush=True)
        server.serve_forever()
