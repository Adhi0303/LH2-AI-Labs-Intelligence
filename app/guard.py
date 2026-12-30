"""A local proxy that lets the browser reach the public internet and nothing else.

Checking a URL before opening it is not enough: a page can redirect, embed or fetch an internal address,
and a hostname can resolve differently a moment later (DNS rebinding). All Chromium traffic goes through
this proxy instead. It resolves each host once, refuses non-public addresses, and connects to exactly the
address it checked.
"""

import socket
import socketserver
import threading
from urllib.parse import urlsplit

from app import urls

REFUSED = b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        pass  # browsers drop connections all the time


class _Handler(socketserver.StreamRequestHandler):
    timeout = 60

    def handle(self):
        first = self.rfile.readline(16_384).decode("latin-1").split()
        headers = []
        while (line := self.rfile.readline(16_384)) not in (b"\r\n", b"\n", b""):
            headers.append(line)
            if len(headers) > 200:
                return
        if len(first) != 3:
            return
        method, target, _ = first
        tunnel = method == "CONNECT"
        try:
            parts = urlsplit(f"//{target}" if tunnel else target)
            host, port = parts.hostname or "", parts.port or (443 if tunnel else 80)
        except ValueError:
            host, port = "", 0
        if not host or (not tunnel and parts.scheme != "http"):
            self.wfile.write(REFUSED)
            return
        upstream = self.server.guard.open(host, port)
        if upstream is None:
            self.wfile.write(REFUSED)
            return
        with upstream:
            if tunnel:
                self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
                kept = [h for h in headers if not h.lower().startswith((b"proxy-", b"connection:"))]
                request = f"{method} {path} HTTP/1.1\r\n".encode("latin-1")
                upstream.sendall(request + b"".join(kept) + b"Connection: close\r\n\r\n")
            self._relay(upstream)

    def _relay(self, upstream: socket.socket) -> None:
        def send():
            try:
                while data := self.rfile.read1(65_536):
                    upstream.sendall(data)
                upstream.shutdown(socket.SHUT_WR)
            except (OSError, ValueError):
                pass

        threading.Thread(target=send, daemon=True).start()
        try:
            while data := upstream.recv(65_536):
                self.wfile.write(data)
        except OSError:
            pass
        finally:
            try:
                self.connection.shutdown(socket.SHUT_RDWR)  # also ends the sender thread
            except OSError:
                pass


class GuardProxy:
    def __init__(self, resolve=None, ports=(80, 443)):
        self.resolve = resolve or urls.public_addresses
        self.ports = ports
        self.refused: list[str] = []

    def open(self, host: str, port: int) -> socket.socket | None:
        addresses = self.resolve(host) if port in self.ports else []
        if not addresses:
            self.refused.append(f"{host}:{port}")
            return None
        for address in addresses:
            try:
                connection = socket.create_connection((address, port), timeout=10)
                connection.settimeout(60)
                return connection
            except OSError:
                continue
        return None

    def __enter__(self):
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.guard = self
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
