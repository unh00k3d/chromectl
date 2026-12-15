"""The authenticating relay (`start --proxy` with credentials): no browser, real sockets.

The upstream here behaves like mitmproxy with proxy auth: it answers keep-alive, serves any
number of requests per connection, and refuses (407) each request that lacks credentials.
"""
import base64
import socket
import threading

import pytest

from chromectl import proxyrelay

AUTH = "Basic " + base64.b64encode(b"u:p").decode()


class _Upstream:
    """A keep-alive HTTP proxy that records the Proxy-Authorization of every request."""

    def __init__(self):
        self.seen = []  # (request line, proxy-authorization or None, connection header)
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(16)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _serve(self, c):
        buf = b""
        with c:
            while True:
                while b"\r\n\r\n" not in buf:
                    chunk = c.recv(65536)
                    if not chunk:
                        return
                    buf += chunk
                head, _, buf = buf.partition(b"\r\n\r\n")
                lines = head.decode().split("\r\n")
                hdrs = {k.strip().lower(): v.strip() for k, _, v in
                        (ln.partition(":") for ln in lines[1:])}
                auth = hdrs.get("proxy-authorization")
                conn = hdrs.get("connection", "")
                self.seen.append((lines[0], auth, conn))
                if auth != AUTH:
                    body = b"auth required"
                    c.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                              b"Proxy-Authenticate: Basic\r\nContent-Length: %d\r\n\r\n%s"
                              % (len(body), body))
                else:
                    body = b"<html><p>ok</p><a href=/x>x</a></html>"
                    close = conn.lower() == "close"
                    c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: %s\r\n\r\n%s"
                              % (len(body), b"close" if close else b"keep-alive", body))
                    if close:
                        return

    def close(self):
        self.srv.close()


@pytest.fixture
def relay():
    up = _Upstream()
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    cfg = proxyrelay.parse_proxy(f"http://u:p@127.0.0.1:{up.port}")
    threading.Thread(target=proxyrelay.serve, args=(port, cfg), daemon=True).start()
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), 0.1).close()
            break
        except OSError:
            threading.Event().wait(0.02)
    yield port, up
    up.close()


def _get(sock, path):
    """Send a Chrome-style absolute-form request on ``sock``; return (status line, body, eof)."""
    sock.sendall(f"GET http://site.test{path} HTTP/1.1\r\nHost: site.test\r\n"
                 "Proxy-Connection: keep-alive\r\n\r\n".encode())
    sock.settimeout(3)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            return None, b"", True
        buf += chunk
    head, _, body = buf.partition(b"\r\n\r\n")
    length = int(next(ln.split(b":")[1] for ln in head.split(b"\r\n")
                      if ln.lower().startswith(b"content-length:")))
    while len(body) < length:
        body += sock.recv(65536)
    try:
        eof = sock.recv(1) == b""
    except socket.timeout:
        eof = False
    return head.split(b"\r\n")[0].decode(), body, eof


def test_plain_http_every_upstream_request_is_authenticated(relay):
    """Chrome reuses a keep-alive socket for the next plain-HTTP request. The relay injects
    credentials per request it parses, so a second request riding the same socket would reach
    the upstream bare (407 — headless Chrome cannot answer it and the page stalls). The relay
    must keep one request per connection: ask the upstream to close, then close the client."""
    port, up = relay
    s = socket.create_connection(("127.0.0.1", port))
    status, body, eof = _get(s, "/")
    assert status == "HTTP/1.1 200 OK" and b"<a href=/x>" in body
    assert eof, "the relay must close the client connection after one plain-HTTP response"
    s.close()
    # the browser's next request opens a fresh connection and is authenticated too
    s2 = socket.create_connection(("127.0.0.1", port))
    assert _get(s2, "/second")[0] == "HTTP/1.1 200 OK"
    s2.close()
    assert [auth for _line, auth, _c in up.seen] == [AUTH, AUTH]
    assert all(conn.lower() == "close" for _l, _a, conn in up.seen)


def test_plain_http_strips_the_clients_hop_by_hop_headers(relay):
    port, up = relay
    s = socket.create_connection(("127.0.0.1", port))
    s.sendall(b"GET http://site.test/ HTTP/1.1\r\nHost: site.test\r\nConnection: keep-alive\r\n"
              b"Proxy-Connection: keep-alive\r\nProxy-Authorization: Basic bm9wZQ==\r\n\r\n")
    s.settimeout(3)
    data = b""
    while b"</html>" not in data:
        chunk = s.recv(65536)
        if not chunk:
            break
        data += chunk
    s.close()
    ((line, auth, conn),) = up.seen
    assert line == "GET http://site.test/ HTTP/1.1"
    assert auth == AUTH and conn.lower() == "close"
