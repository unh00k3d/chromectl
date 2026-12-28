"""Connecting to `localhost` when the debug port is one the OS also hands out as source port.

Chrome listens on 127.0.0.1 only, and `localhost` tries ::1 first. Nothing listens there, but
once in a while the OS picks the target port itself as the source port: TCP then connects the
socket to itself, and whoever uses it reads its own request back. By chance that happens about
once in 16,000 connections; the fixture below makes it happen every time.
"""
import contextlib
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from chromectl import cli, session

from .conftest import free_port


def _has_ipv6():
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET6) as s:
        s.bind(("::1", 0))
        return any(i[0] == socket.AF_INET6 for i in socket.getaddrinfo("localhost", 80))
    return False


@pytest.fixture
def self_connect(monkeypatch):
    """Every connection to ::1 uses the target port as its source port. Yields the hits."""
    if not _has_ipv6():
        pytest.skip("localhost has no IPv6 address here")
    hits = []

    class Socket(socket.socket):
        def connect(self, address):
            if self.family == socket.AF_INET6:
                # close with a reset: no TIME_WAIT that would block the next forced one
                self.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                self.bind(address[:2])
                super().connect(address)
                assert self.getsockname() == self.getpeername()
                hits.append(address[1])
            else:
                super().connect(address)

    monkeypatch.setattr(socket, "socket", Socket)
    return hits


@pytest.fixture
def web():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_port
    srv.shutdown()
    srv.server_close()


def test_the_browser_answers_when_the_first_address_connects_to_itself(chrome, self_connect):
    """This was `timed out` after 10 s over HTTP, `Invalid status line: 'GET /devtools…` after that."""
    begun = time.time()
    ws = cli.browser_ws("localhost", chrome)
    assert self_connect == [chrome]
    c = session.CDP(ws)
    try:
        assert "Chrome" in c.call("Browser.getVersion")["product"]
    finally:
        c.close()
    assert self_connect == [chrome, chrome]
    assert time.time() - begun < 5


def test_replay_reaches_a_localhost_server_when_the_first_address_connects_to_itself(web, self_connect):
    got = cli._send_raw({"method": "GET", "url": f"http://localhost:{web}/", "headers": {}}, timeout=3)
    assert self_connect == [web]
    assert got["status"] == 200, got


def test_a_socket_connected_to_itself_is_not_a_browser(self_connect):
    port, begun = free_port(), time.time()
    with pytest.raises(ConnectionRefusedError):
        cli._http("localhost", port, "/json/version")
    assert cli._port_alive("localhost", port) is False
    assert self_connect == [port, port]
    assert time.time() - begun < 3
