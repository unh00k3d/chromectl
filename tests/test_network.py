"""Network lane: request log (D2), idle (D3), cross-process in-flight (D4) and D5.

D2/D3/D4 also have gap tests in tests/test_gaps.py; the extra cases here cover
WebSocket, SSE, workers and cross-origin frames, child sessions, and the
one-shot / `run` / daemon paths.
"""
import base64
import contextlib
import hashlib
import json
import os
import queue
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import types
from functools import partial
from http.server import ThreadingHTTPServer

import pytest

from chromectl import cli as cx
from chromectl import netlog, session
from chromectl.session import CDP

from .conftest import FIXTURES, QuietHandler, free_port


class _NetHandler(QuietHandler):
    """Static fixtures plus the endpoints the network tests need."""

    def _send(self, status, body=b"", ctype="text/html; charset=utf-8", headers=()):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.close_connection = True
        try:
            for i in range(3):
                self.wfile.write(f"data: event {i}\n\n".encode())
                self.wfile.flush()
                time.sleep(0.05)
            while not self.server.net_stop.is_set():
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                self.server.net_stop.wait(0.2)
        except (OSError, ValueError):
            pass

    @staticmethod
    def _frame(opcode, payload=b""):
        n = len(payload)
        if n < 126:
            head = bytes([0x80 | opcode, n])
        elif n < 65536:
            head = bytes([0x80 | opcode, 126]) + struct.pack("!H", n)
        else:
            head = bytes([0x80 | opcode, 127]) + struct.pack("!Q", n)
        return head + payload

    def _ws(self):
        key = self.headers.get("Sec-WebSocket-Key", "")
        accept = base64.b64encode(hashlib.sha1(
            (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
        self.wfile.write((
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        self.wfile.flush()
        self.close_connection = True
        self.connection.settimeout(1.0)
        try:
            while not self.server.net_stop.is_set():
                try:
                    hdr = self.rfile.read(2)
                except socket.timeout:
                    continue
                if not hdr or len(hdr) < 2:
                    break
                b1, b2 = hdr[0], hdr[1]
                opcode = b1 & 0x0F
                masked = bool(b2 & 0x80)
                n = b2 & 0x7F
                if n == 126:
                    n = struct.unpack("!H", self.rfile.read(2))[0]
                elif n == 127:
                    n = struct.unpack("!Q", self.rfile.read(8))[0]
                mask = self.rfile.read(4) if masked else b""
                data = self.rfile.read(n) if n else b""
                if masked:
                    data = bytes(c ^ mask[i % 4] for i, c in enumerate(data))
                if opcode == 1:
                    self.wfile.write(self._frame(1, data))
                    self.wfile.flush()
                elif opcode == 8:
                    break
        except (OSError, ValueError):
            pass

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/sse":
            return self._sse()
        if path == "/ws":
            return self._ws()
        if path == "/slow":
            time.sleep(2.0)
            return self._send(200, b"<title>slow</title>done")
        if path == "/redir":
            return self._send(302, b"", headers=[("Location", "/data.json?after=1")])
        return super().do_GET()


@pytest.fixture(scope="session")
def net_server():
    port = free_port()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), partial(_NetHandler, directory=FIXTURES))
    httpd.daemon_threads = True
    httpd.net_stop = threading.Event()
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        httpd.net_stop.set()
        httpd.shutdown()
        httpd.server_close()


def _ws_url(base):
    return "ws://" + base.split("//", 1)[1] + "/ws"


def value(jcli, tid, expr):
    got, rc = jcli("eval", tid, expr)
    assert rc == 0, got
    return got


# --- D5: capture must include WebSocket, SSE, worker and frame traffic -------------
def test_capture_sees_a_websocket_and_its_messages(jcli, tab, net_server, tmp_path):
    url = f"{net_server}/net_ws.html?ws={_ws_url(net_server)}"
    har = tmp_path / "ws.har"
    tid = tab(url)
    t0 = time.time()
    got, rc = jcli("capture", "--attach", tid, "--reload", "--max", "6", "--quiet", "0.8",
                   "--har", str(har), timeout=30)
    assert rc == 0, got
    assert time.time() - t0 < 3.5, "an open WebSocket kept capture --quiet running"
    ws = [t for t in got["transactions"] if t["type"] == "WebSocket"]
    assert ws, got["transactions"]
    w = ws[0]
    assert w["url"].startswith("ws://") and w["status"] == 101, w
    assert w["messages"] == {"sent": 1, "received": 1}, w
    entry = next(e for e in json.loads(har.read_text())["log"]["entries"]
                 if e["request"]["url"].startswith("ws://"))
    msgs = entry.get("_webSocketMessages") or []
    assert [m["type"] for m in msgs] == ["send", "receive"], entry
    assert any(m["data"] == "ping" for m in msgs), msgs


def test_capture_lists_sse_early_and_quiet_ends(jcli, tab, net_server):
    tid = tab(f"{net_server}/net_sse.html")
    # The stream never ends; --quiet must ignore it and stop long before --max.
    t0 = time.time()
    got, rc = jcli("capture", "--attach", tid, "--reload", "--max", "8", "--quiet", "0.6",
                   timeout=20)
    elapsed = time.time() - t0
    assert rc == 0, got
    assert elapsed < 3.5, f"capture waited {elapsed:.1f}s for an endless SSE stream"
    sse = [t for t in got["transactions"] if t["type"] == "EventSource"]
    assert sse, got["transactions"]
    assert sse[0]["status"] == 200 and sse[0]["events"] == 3, sse[0]


def test_capture_lists_worker_requests_with_from_worker(jcli, tab, net_server):
    tid = tab(f"{net_server}/net_worker.html")
    got, rc = jcli("capture", "--attach", tid, "--reload", "--max", "6", "--quiet", "0.8",
                   timeout=30)
    assert rc == 0, got
    hit = [t for t in got["transactions"] if "/data.json?from=worker" in (t["url"] or "")]
    assert hit and hit[0].get("from") == "worker", got["transactions"]


def test_capture_lists_cross_origin_frame_requests_with_from_iframe(jcli, tab, net_server):
    tid = tab(f"{net_server}/net_frame.html")
    got, rc = jcli("capture", "--attach", tid, "--reload", "--max", "6", "--quiet", "0.8",
                   timeout=30)
    assert rc == 0, got
    hit = [t for t in got["transactions"] if "/data.json?from=iframe" in (t["url"] or "")]
    assert hit and hit[0].get("from") == "iframe", got["transactions"]
    assert hit[0]["bytes"] > 0, hit[0]          # body fetched on the session where it finished


# --- unit: RequestLog without Chrome ------------------------------------------------
def _m(method, params=None, sid=None):
    m = {"method": method, "params": params or {}}
    if sid:
        m["sessionId"] = sid
    return m


def _will(rid, url, typ="Fetch", has_extra=False, redirect=None, redirect_extra=False,
          frame_id=None, wall=100.0, method="GET", sid=None):
    p = {"requestId": rid, "request": {"url": url, "method": method, "headers": {}},
         "type": typ, "wallTime": wall, "hasExtraInfo": has_extra}
    if redirect is not None:
        p["redirectResponse"] = redirect
        p["redirectHasExtraInfo"] = redirect_extra
    if frame_id:
        p["frameId"] = frame_id
    return _m("Network.requestWillBeSent", p, sid=sid)


def test_requestlog_redirect_is_its_own_hop_and_extra_info_matches():
    bodies = []
    log = netlog.RequestLog(on_body=lambda rec, sid: bodies.append((rec["requestId"], sid)))
    # both hops' request extras arrive before their main events, in hop order
    log.feed(_m("Network.requestWillBeSentExtraInfo",
                {"requestId": "r1", "headers": {"X-Hop": "one"}}))
    log.feed(_m("Network.requestWillBeSentExtraInfo",
                {"requestId": "r1", "headers": {"X-Hop": "two"}}))
    out1 = log.feed(_will("r1", "http://x/a", typ="Document", has_extra=True))
    assert out1 == []
    # the redirect hop's response extra info also arrives before its main event
    log.feed(_m("Network.responseReceivedExtraInfo",
                {"requestId": "r1", "statusCode": 303,
                 "headers": {"Location": "/b", "Set-Cookie": "a=1"}}))
    red = {"status": 303, "headers": {"Location": "/b"}, "url": "http://x/a"}
    out2 = log.feed(_will("r1", "http://x/b", typ="Document", has_extra=True,
                          redirect=red, redirect_extra=True, wall=101.0))
    assert [r["requestId"] for r in out2] == ["r1"]
    hop1 = log.records[0]
    assert hop1["statusCode"] == 303
    assert hop1["redirectURL"] == "http://x/b"
    assert hop1["reqRawHeaders"] == {"X-Hop": "one"}
    assert hop1["respRawHeaders"] == {"Location": "/b", "Set-Cookie": "a=1"}
    assert hop1["resp"] is red
    log.feed(_m("Network.responseReceived",
                {"requestId": "r1", "type": "Document", "hasExtraInfo": True,
                 "response": {"status": 200, "url": "http://x/b", "mimeType": "text/html",
                              "headers": {}}}))
    log.feed(_m("Network.responseReceivedExtraInfo",
                {"requestId": "r1", "statusCode": 200,
                 "headers": {"Content-Type": "text/html"}}))
    hop2 = log.records[1]
    assert hop2["reqRawHeaders"] == {"X-Hop": "two"}
    assert hop2["respRawHeaders"] == {"Content-Type": "text/html"}
    assert hop2["statusCode"] == 200
    # finish arrives on another session than the start; body is fetched on that session
    log.feed(_m("Network.loadingFinished", {"requestId": "r1"}, sid="child-1"))
    assert bodies == [("r1", "child-1")]
    assert len(log.records) == 2


def test_requestlog_redirect_without_known_previous_hop_still_lists_it():
    log = netlog.RequestLog()
    red = {"status": 302, "headers": {"location": "http://x/next"}, "url": "http://x/old"}
    out = log.feed(_will("r2", "http://x/next", redirect=red))
    assert len(out) == 1
    assert log.records[0]["statusCode"] == 302
    assert log.records[0]["redirectURL"] == "http://x/next"


def test_requestlog_websocket_counts_messages_without_a_body():
    bodies = []
    log = netlog.RequestLog(on_body=lambda rec, sid: bodies.append(rec))
    log.feed(_m("Network.webSocketCreated", {"requestId": "w", "url": "ws://x/sock"}))
    log.feed(_m("Network.webSocketWillSendHandshakeRequest",
                {"requestId": "w", "wallTime": 5.0,
                 "request": {"headers": {"Upgrade": "websocket"}}, "timestamp": 5.0}))
    out = log.feed(_m("Network.webSocketHandshakeResponseReceived",
                      {"requestId": "w", "timestamp": 5.1,
                       "response": {"status": 101, "headers": {}}}))
    assert len(out) == 1
    rec = out[0]
    assert rec["type"] == "WebSocket" and rec["statusCode"] == 101
    assert rec["req"]["url"] == "ws://x/sock"
    log.feed(_m("Network.webSocketFrameSent",
                {"requestId": "w", "timestamp": 5.2,
                 "response": {"opcode": 1, "payloadData": "hi"}}))
    log.feed(_m("Network.webSocketFrameReceived",
                {"requestId": "w", "timestamp": 5.3,
                 "response": {"opcode": 1, "payloadData": "yo"}}))
    log.feed(_m("Network.webSocketFrameSent",
                {"requestId": "w", "timestamp": 5.4,
                 "response": {"opcode": 1, "payloadData": "again"}}))
    log.feed(_m("Network.loadingFinished", {"requestId": "w"}))
    assert rec["messages"] == {"sent": 2, "received": 1}
    assert [x["type"] for x in rec["wsMessages"]] == ["send", "receive", "send"]
    assert rec["wsMessages"][0]["data"] == "hi"
    assert bodies == []


def test_requestlog_sse_is_listed_on_headers_and_counts_events():
    bodies = []
    log = netlog.RequestLog(on_body=lambda rec, sid: bodies.append(rec))
    log.feed(_will("s1", "http://x/events", typ="EventSource"))
    assert log.records == []
    out = log.feed(_m("Network.responseReceived",
                      {"requestId": "s1", "type": "EventSource", "hasExtraInfo": False,
                       "response": {"status": 200, "url": "http://x/events",
                                    "mimeType": "text/event-stream", "headers": {}}}))
    assert len(out) == 1 and out[0]["type"] == "EventSource"
    assert out[0]["events"] == 0
    for _ in range(3):
        log.feed(_m("Network.eventSourceMessageReceived",
                    {"requestId": "s1", "eventName": "message", "data": "x"}))
    assert out[0]["events"] == 3
    log.feed(_m("Network.loadingFinished", {"requestId": "s1"}))
    assert bodies == []


def test_requestlog_attributes_worker_and_iframe_requests():
    log = netlog.RequestLog()
    log.feed(_m("Target.attachedToTarget",
                {"sessionId": "fw", "targetInfo": {"type": "iframe", "targetId": "frame-1"}}))
    log.feed(_m("Target.attachedToTarget",
                {"sessionId": "wk", "targetInfo": {"type": "worker", "targetId": "w-1"}}))
    log.feed(_will("a", "http://x/data", frame_id="frame-1"))
    assert log.record_for("a").get("from") == "iframe"   # started on main, frameId is iframe
    log.feed(_will("b", "http://x/wfetch", sid="wk"))
    assert log.record_for("b").get("from") == "worker"
    # a worker script starts on the main session and finishes on the worker's
    log.feed(_will("c", "http://x/worker.js", typ="Script"))
    log.feed(_m("Network.responseReceived",
                {"requestId": "c", "type": "Script", "hasExtraInfo": False,
                 "response": {"status": 200, "url": "http://x/worker.js", "headers": {}}}))
    log.feed(_m("Network.loadingFinished", {"requestId": "c"}, sid="wk"))
    assert log.records[-1].get("from") == "worker"
    # and a cross-origin frame document that finishes on the child session
    log.feed(_will("d", "http://x/frame.html", typ="Document"))
    log.feed(_m("Network.responseReceived",
                {"requestId": "d", "type": "Document", "hasExtraInfo": False,
                 "response": {"status": 200, "url": "http://x/frame.html", "headers": {}}}))
    assert log.records[-1].get("from") is None
    log.feed(_m("Network.loadingFinished", {"requestId": "d"}, sid="fw"))
    assert log.records[-1].get("from") == "iframe"
    # detached sessions are forgotten
    log.feed(_m("Target.detachedFromTarget", {"sessionId": "fw"}))
    log.feed(_will("e", "http://x/x", sid="fw"))
    assert "from" not in log.record_for("e")


def test_requestlog_late_response_creates_a_record():
    log = netlog.RequestLog()
    out = log.feed(_m("Network.responseReceived",
                      {"requestId": "late", "type": "Document", "hasExtraInfo": False,
                       "response": {"status": 200, "url": "http://x/late.html",
                                    "mimeType": "text/html", "headers": {}}}))
    assert len(out) == 1 and out[0]["req"]["url"] == "http://x/late.html"
    assert out[0]["statusCode"] == 200


def test_tracker_tracks_redirects_ignores_streams_and_data_urls():
    tr = netlog.RequestTracker()
    assert tr.idle(0)
    tr.feed(_will("r", "http://x/a", typ="XHR"))
    assert tr.count == 1 and tr.urls() == ["http://x/a"] and not tr.idle(0)
    tr.feed(_will("r", "http://x/b", typ="XHR", redirect={"status": 302}))
    assert tr.count == 1 and tr.urls() == ["http://x/b"]
    tr.feed(_m("Network.loadingFinished", {"requestId": "r"}))
    assert tr.count == 0 and not tr.idle(500)
    tr.last -= 1
    assert tr.idle(500)
    for i, (typ, url) in enumerate([("WebSocket", "ws://x/s"),
                                    ("EventSource", "http://x/sse"),
                                    ("Fetch", "data:text/plain,hi"),
                                    ("Script", "blob:http://x/123")]):
        tr.feed(_m("Network.webSocketCreated", {"requestId": f"w{i}", "url": "ws://x/s"}))
        tr.feed(_will(f"i{i}", url, typ=typ))
    assert tr.count == 0 and tr.idle(500)
    tr.feed(_m("Network.eventSourceMessageReceived", {"requestId": "i1", "data": "x"}))
    assert tr.idle(500)


def test_tracker_seed_and_seeded_entries():
    tr = netlog.RequestTracker()
    tr.feed(_will("live", "http://x/live"))
    tr.seed([{"requestId": "live", "url": "http://x/other", "type": "Fetch", "time": 1.0},
             {"requestId": "s1", "url": "http://x/slow", "type": "Fetch", "time": 2.0},
             {"requestId": "bad", "url": "blob:http://x/x", "type": "", "time": 2.0}])
    assert tr.count == 2 and tr.urls() == ["http://x/live", "http://x/slow"]
    seeded = tr.seeded_entries()
    assert len(seeded) == 1 and seeded[0]["requestId"] == "s1"
    entries = tr.entries()
    assert {e["requestId"] for e in entries} == {"live", "s1"}
    assert all(set(e) == {"requestId", "url", "type", "time"} for e in entries)
    tr.remove("s1")
    assert tr.count == 1 and tr.seeded_entries() == []


def test_events_skip_child_sessions_unless_asked():
    c = types.SimpleNamespace(buf=[], q=queue.Queue())
    c.q.put({"method": "A"})
    c.q.put({"method": "B", "sessionId": "s1"})
    c.q.put({"method": "C"})
    got = [m for m in session.events(c, time.time() + 0.3) if m is not None]
    assert [m["method"] for m in got] == ["A", "C"]
    c.q.put({"method": "B", "sessionId": "s1"})
    got = [m for m in session.events(c, time.time() + 0.3, sessions=True) if m is not None]
    assert [m["method"] for m in got] == ["B"]


def test_net_file_helpers_are_per_tab_0600_and_tolerant(tmp_path, monkeypatch):
    monkeypatch.setattr(cx, "NET_DIR", str(tmp_path / "net"))
    t = {"id": "TAB1"}
    tr = netlog.RequestTracker()
    tr.feed(_will("r9", "http://x/slow", typ="Fetch", wall=time.time()))
    c = types.SimpleNamespace(tracker=tr)
    cx._note_inflight(c, t)
    path = os.path.join(str(tmp_path / "net"), "TAB1.json")
    assert os.path.exists(path)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    seeds = cx._read_net_file(t)
    assert len(seeds) == 1 and seeds[0]["requestId"] == "r9"
    assert set(seeds[0]) == {"requestId", "url", "type", "time"}
    # empty tracker removes the file
    tr2 = netlog.RequestTracker()
    cx._note_inflight(types.SimpleNamespace(tracker=tr2), t)
    assert not os.path.exists(path)
    # unreadable / malformed / stale entries never raise
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").write("{not json")
    assert cx._read_net_file(t) == []
    open(path, "w").write(json.dumps({"entries": ["x", {"requestId": 1}, {
        "requestId": "old", "url": "http://x/old", "time": time.time() - 120}]}))
    assert cx._read_net_file(t) == []
    open(path, "w").write(json.dumps([{
        "requestId": "ok", "url": "http://x/ok", "type": "Fetch", "time": time.time()}]))
    assert [e["requestId"] for e in cx._read_net_file(t)] == ["ok"]


# --- fixtures for browser tests ------------------------------------------------------
@pytest.fixture
def spawn(chrome, state_env):
    procs = []

    def run(*args):
        p = subprocess.Popen([sys.executable, "-m", "chromectl", "--port", str(chrome),
                              *[str(x) for x in args]],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             env=state_env)
        procs.append(p)
        return p

    yield run
    for p in procs:
        if p.poll() is None:
            p.kill()
            p.communicate()


@contextlib.contextmanager
def daemon_cx(chrome, state_env, short_tmp):
    env = dict(state_env, HOME=str(short_tmp))

    def cx(*args):
        return subprocess.run([sys.executable, "-m", "chromectl", "--port", str(chrome),
                               *[str(x) for x in args]],
                              capture_output=True, text=True, timeout=90, env=env)

    r = cx("daemon", "start")
    assert r.returncode == 0, r.stdout + r.stderr
    try:
        yield cx, env
    finally:
        cx("daemon", "stop")


def _wait_until(fn, timeout=6.0, step=0.08):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        last = fn()
        if last:
            return last
        time.sleep(step)
    return last


def _jres(p):
    try:
        return json.loads(p.stdout)
    except ValueError:
        raise AssertionError(f"not JSON rc={p.returncode}: {p.stdout!r} {p.stderr!r}")


# --- capture: redirect hop in JSON, raw dump and HAR --------------------------------
def test_capture_redirect_hop_has_status_redirect_url_and_no_body(jcli, tab, net_server, tmp_path):
    tid = tab(f"{net_server}/net_redir.html")
    har = tmp_path / "redir.har"
    out = tmp_path / "redir.txt"
    got, rc = jcli("capture", "--attach", tid, "--reload", "--max", "5", "--quiet", "0.7",
                   "--har", str(har), "--out", str(out), timeout=30)
    assert rc == 0, got
    red = [t for t in got["transactions"] if (t["url"] or "").endswith("/redir")]
    final = [t for t in got["transactions"] if (t["url"] or "").endswith("/data.json?after=1")]
    assert red and red[0]["status"] == 302, got["transactions"]
    assert red[0].get("redirectURL", "").endswith("/data.json?after=1"), red[0]
    assert final and final[0]["status"] == 200, got["transactions"]
    raw = out.read_text()
    assert "GET /redir HTTP/2" in raw and "GET /data.json?after=1 HTTP/2" in raw
    entries = json.loads(har.read_text())["log"]["entries"]
    har_red = [e for e in entries if e["request"]["url"].endswith("/redir")]
    har_final = [e for e in entries if e["request"]["url"].endswith("/data.json?after=1")]
    assert har_red and har_red[0]["response"]["status"] == 302, entries
    assert har_red[0]["response"]["redirectURL"].endswith("/data.json?after=1"), har_red[0]
    assert har_final and har_final[0]["response"]["status"] == 200


# --- watch uses RequestLog too ------------------------------------------------------
def test_watch_keeps_a_redirect_hop_and_worker_and_ws_and_sse(jcli, tab, spawn, net_server):
    tid = tab(f"{net_server}/net_redir.html")
    p = spawn("watch", tid, "--max", "2.5", "--json")
    time.sleep(0.6)
    assert jcli("eval", tid, "fetch('/redir?again=1').then(r => r.text())")[1] == 0
    out, err = p.communicate(timeout=20)
    assert p.returncode == 0, out + err
    reqs = json.loads(out)["requests"]
    red = [r for r in reqs if "/redir?again=1" in (r["url"] or "")]
    assert red and red[0]["status"] == 302, reqs
    assert any("/data.json?after=1" in (r["url"] or "") and r["status"] == 200 for r in reqs), reqs

    # worker and cross-origin frame requests are attributed in watch
    tid2 = tab(f"{net_server}/empty.html")
    p = spawn("watch", tid2, "--max", "2.2", "--json")
    time.sleep(0.6)
    assert jcli("goto", tid2, f"{net_server}/net_worker.html")[1] == 0
    time.sleep(1.0)
    out, err = p.communicate(timeout=20)
    assert p.returncode == 0, out + err
    reqs = json.loads(out)["requests"]
    w = [r for r in reqs if "from=worker" in (r["url"] or "")]
    assert w and w[0].get("from") == "worker", reqs

    p = spawn("watch", tid2, "--max", "2.2", "--json")
    time.sleep(0.6)
    assert jcli("goto", tid2, f"{net_server}/net_frame.html")[1] == 0
    time.sleep(1.0)
    out, err = p.communicate(timeout=20)
    assert p.returncode == 0, out + err
    reqs = json.loads(out)["requests"]
    f = [r for r in reqs if "from=iframe" in (r["url"] or "")]
    assert f and f[0].get("from") == "iframe", reqs

    # websocket handshake/frames and SSE event count in watch JSON
    p = spawn("watch", tid2, "--max", "2.2", "--json")
    time.sleep(0.6)
    assert jcli("goto", tid2, f"{net_server}/net_ws.html?ws={_ws_url(net_server)}")[1] == 0
    time.sleep(1.0)
    out, err = p.communicate(timeout=20)
    assert p.returncode == 0, out + err
    reqs = json.loads(out)["requests"]
    ws = [r for r in reqs if r.get("type") == "WebSocket"]
    assert ws and ws[0]["status"] == 101 and ws[0]["messages"] == {"sent": 1, "received": 1}, reqs

    p = spawn("watch", tid2, "--max", "2.2", "--json")
    time.sleep(0.6)
    assert jcli("goto", tid2, f"{net_server}/net_sse.html")[1] == 0
    time.sleep(1.0)
    out, err = p.communicate(timeout=20)
    assert p.returncode == 0, out + err
    reqs = json.loads(out)["requests"]
    sse = [r for r in reqs if r.get("type") == "EventSource"]
    assert sse and sse[0]["status"] == 200 and sse[0]["events"] == 3, reqs


def test_daemon_buffer_keeps_redirect_hop(jcli, tab, chrome, state_env, short_tmp, net_server):
    tid = tab(f"{net_server}/net_redir.html")
    with daemon_cx(chrome, state_env, short_tmp) as (cx, env):
        p = cx("--daemon", "buffer", "start", tid, "--json")
        assert p.returncode == 0, p.stdout + p.stderr
        assert jcli("eval", tid, "fetch('/redir?buf=1').then(r => r.text())")[1] == 0
        time.sleep(0.8)
        p = cx("--daemon", "buffer", "list", "--json")
        assert p.returncode == 0, p.stdout + p.stderr
        txs = json.loads(p.stdout)["transactions"]
        red = [t for t in txs if "/redir?buf=1" in (t["url"] or "")]
        final = [t for t in txs if "/data.json?after=1" in (t["url"] or "")]
        assert red and red[0]["status"] == 302, txs
        assert final and final[0]["status"] == 200, txs
        cx("--daemon", "buffer", "stop", "--json")


# --- child sessions ------------------------------------------------------------------
def _cdp_for(jcli, tid):
    t = next(x for x in jcli("list")[0] if x["id"] == tid)
    return CDP(t["webSocketDebuggerUrl"])


def test_wait_children_waits_for_an_existing_iframe(jcli, tab, net_server):
    tid = tab(f"{net_server}/net_frame.html")
    time.sleep(0.3)
    c = _cdp_for(jcli, tid)
    try:
        c.attach_page()
        c.attach_children()
        n = c.wait_children(timeout=2.0)
        assert n >= 1 and any(i["type"] == "iframe" for i in c.children.values()), c.children
    finally:
        c.close()


def test_attached_children_are_resumed_while_and_after_a_command_dies(jcli, tab, spawn,
                                                                      net_server):
    tid = tab(f"{net_server}/net_late.html")
    c = _cdp_for(jcli, tid)
    try:
        c.attach_page()
        c.attach_children()
        c.wait_children(timeout=1.0)
        assert jcli("click", tid, "--selector", "#w")[1] == 0
        ok = _wait_until(lambda: value(jcli, tid, "document.getElementById('out').textContent")
                         .startswith("worker:1:"))
        assert ok, "a late worker did not run while attached"
        assert _wait_until(lambda: any(i["type"] == "worker" for i in c.children.values())), \
            c.children
        assert jcli("click", tid, "--selector", "#f")[1] == 0
        ok = _wait_until(lambda: value(jcli, tid, "document.title") == "frame loaded")
        assert ok, "a late cross-origin iframe did not load while attached"
        assert _wait_until(lambda: any(i["type"] == "iframe" for i in c.children.values())), \
            c.children
    finally:
        c.close()

    # Now a real command that attaches children and is killed mid-flight.
    tid2 = tab(f"{net_server}/net_late.html")
    proc = spawn("capture", "--attach", tid2, "--max", "30", "--quiet", "5", "--json")
    time.sleep(0.9)
    assert proc.poll() is None, proc.communicate()
    assert jcli("click", tid2, "--selector", "#w")[1] == 0
    assert _wait_until(lambda: value(jcli, tid2, "document.getElementById('out').textContent")
                       .startswith("worker:1:")), "worker paused under capture"
    assert jcli("click", tid2, "--selector", "#f")[1] == 0
    assert _wait_until(lambda: value(jcli, tid2, "document.title") == "frame loaded"), \
        "iframe paused under capture"
    proc.kill()
    proc.communicate(timeout=10)
    assert jcli("click", tid2, "--selector", "#w")[1] == 0
    assert _wait_until(lambda: value(jcli, tid2, "document.getElementById('out').textContent")
                       .startswith("worker:2:")), "page stopped working after the command died"
    assert value(jcli, tid2, "1 + 1") == 2

    # Killing the command right as a child is being attached must not leave it paused either.
    value(jcli, tid2, "document.title = 'reset'")
    proc2 = spawn("capture", "--attach", tid2, "--max", "30", "--quiet", "5", "--json")
    time.sleep(0.9)
    assert jcli("click", tid2, "--selector", "#f")[1] == 0
    proc2.kill()
    proc2.communicate(timeout=10)
    assert _wait_until(lambda: value(jcli, tid2, "document.title") == "frame loaded"), \
        "a child attached right before the command died stayed paused"


def test_a_dialog_in_a_cross_origin_frame_is_answered(jcli, tab, net_server):
    tid = tab(f"{net_server}/empty.html")
    got, rc = jcli("goto", tid, f"{net_server}/net_frame_alert.html", "--wait", "networkidle",
                   "--timeout", "4", "--on-dialog", "accept")
    assert rc == 0, got
    assert got["networkIdle"] is True, got
    dlg = (got.get("dialog") or [{}])[0]
    assert dlg.get("message") == "child dialog" and dlg.get("action") == "accepted", got
    assert value(jcli, tid, "1 + 1") == 2


# --- D3: one tracker, idle across sessions, honest misses ----------------------------
@pytest.mark.parametrize("path", ["/net_worker.html", "/net_frame.html", "/net_blob.html"])
def test_d3_static_pages_with_workers_frames_and_blobs_settle(jcli, tab, net_server, path):
    tid = tab(f"{net_server}/net_poll.html")
    got, rc = jcli("goto", tid, net_server + path, "--wait", "networkidle", "--timeout", "5")
    assert rc == 0 and got["loaded"] is True and got["networkIdle"] is True, got


def test_d3_networkidle_inside_run_and_daemon(jcli, tab, chrome, state_env, short_tmp, net_server):
    tid = tab(f"{net_server}/empty.html")
    got, rc = jcli("run", "--target", tid,
                   "--step", f"goto {net_server}/net_frame.html --wait networkidle --timeout 5")
    assert rc == 0, got
    assert got["results"][0]["result"]["networkIdle"] is True, got
    with daemon_cx(chrome, state_env, short_tmp) as (cx, env):
        p = cx("--daemon", "goto", tid, f"{net_server}/net_worker.html",
               "--wait", "networkidle", "--timeout", "5", "--json")
        assert p.returncode == 0, p.stdout + p.stderr
        assert json.loads(p.stdout)["networkIdle"] is True, p.stdout


def test_d3_polling_page_is_reported_not_idle_and_quick(jcli, cli, tab, net_server):
    tid = tab(f"{net_server}/empty.html")
    t0 = time.time()
    got, rc = jcli("goto", tid, f"{net_server}/net_poll.html", "--wait", "networkidle",
                   "--timeout", "2")
    elapsed = time.time() - t0
    assert rc == 0, got
    assert got["loaded"] is True and got["networkIdle"] is False, got
    assert got.get("inflight") and any("/data.json" in u for u in got["inflight"]), got
    assert elapsed < 4.2, f"goto poll took {elapsed:.1f}s for a 2s timeout"
    p = cli("goto", tid, f"{net_server}/net_poll.html", "--wait", "networkidle",
            "--timeout", "1.2")
    assert p.returncode == 0
    assert "loaded, network still busy" in p.stdout, p.stdout


def test_d3_wait_network_idle_on_polling_page_times_out_with_urls(jcli, tab, net_server):
    tid = tab(f"{net_server}/net_poll.html")
    t0 = time.time()
    got, rc = jcli("wait", tid, "--network-idle", "--timeout", "1500ms")
    elapsed = time.time() - t0
    assert rc == 1 and got["error"]["kind"] == "timeout", got
    assert "data.json" in got["error"]["message"], got
    assert elapsed < 3.2, f"wait timed out after {elapsed:.1f}s"


# --- D4: across processes, in run, through the daemon --------------------------------
def _net_path(tid, home=None):
    return os.path.join(home or os.environ["HOME"], ".chromectl", "net", f"{tid}.json")


def test_d4_one_shot_click_writes_inflight_file_and_wait_clears_it(jcli, tab, net_server):
    tid = tab(f"{net_server}/net_slow.html")
    got, rc = jcli("click", tid, "--selector", "#sl")
    assert rc == 0 and got["ok"], got
    path = _net_path(tid)
    assert os.path.exists(path), "click did not record its in-flight request"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    data = json.load(open(path))
    entries = data["entries"]
    assert entries and all(set(e) == {"requestId", "url", "type", "time"} for e in entries), data
    assert any((e["url"] or "").endswith("/slow") for e in entries), entries
    assert jcli("wait", tid, "--network-idle")[1] == 0
    assert value(jcli, tid, "document.title") == "slowdone"
    assert not os.path.exists(path), "wait --network-idle did not remove the file"


def test_d4_inside_run(jcli, tab, net_server):
    tid = tab(f"{net_server}/net_slow.html")
    t0 = time.time()
    got, rc = jcli("run", "--target", tid,
                   "--step", "click --selector #sl",
                   "--step", "wait --network-idle --timeout 8s")
    elapsed = time.time() - t0
    assert rc == 0, got
    assert elapsed > 1.0, "wait --network-idle returned before the slow request finished"
    assert value(jcli, tid, "document.title") == "slowdone"
    assert not os.path.exists(_net_path(tid))


def test_d4_through_the_daemon(jcli, tab, chrome, state_env, short_tmp, net_server):
    tid = tab(f"{net_server}/net_slow.html")
    with daemon_cx(chrome, state_env, short_tmp) as (cx, env):
        p = cx("--daemon", "click", tid, "--selector", "#sl", "--json")
        assert p.returncode == 0, p.stdout + p.stderr
        path = _net_path(tid, env["HOME"])
        assert os.path.exists(path), "daemon click did not record its in-flight request"
        t0 = time.time()
        p = cx("--daemon", "wait", tid, "--network-idle", "--json")
        elapsed = time.time() - t0
        assert p.returncode == 0, p.stdout + p.stderr
        assert elapsed > 1.0, "daemon wait returned before the slow request finished"
        assert value(jcli, tid, "document.title") == "slowdone"
        assert not os.path.exists(path)


def test_d4_goto_and_reload_leave_a_file_for_work_after_load(jcli, tab, net_server):
    tid = tab(f"{net_server}/empty.html")
    got, rc = jcli("goto", tid, f"{net_server}/net_after_load.html", "--wait", "domcontentloaded")
    assert rc == 0, got
    assert _wait_until(lambda: os.path.exists(_net_path(tid)), timeout=1.0), \
        "goto did not record the fetch started on DOMContentLoaded"
    assert jcli("wait", tid, "--network-idle")[1] == 0
    assert value(jcli, tid, "document.title") == "slowdone"
    got, rc = jcli("reload", tid)
    assert rc == 0, got
    assert _wait_until(lambda: os.path.exists(_net_path(tid)), timeout=1.0), \
        "reload did not record the fetch started on DOMContentLoaded"
    assert jcli("wait", tid, "--network-idle")[1] == 0
    assert not os.path.exists(_net_path(tid))


def test_d4_resource_timing_clears_an_already_finished_seed(jcli, tab, net_server):
    tid = tab(f"{net_server}/net_seed.html")
    assert _wait_until(lambda: value(jcli, tid, "document.title") == "seeded")
    info = value(jcli, tid, "(() => { const e = performance.getEntriesByType('resource')"
                            ".find(e => e.name.includes('/data.json?done=1'));"
                            " return [performance.timeOrigin, e.startTime, e.name]; })()")
    origin_ms, start_ms, url = info
    path = _net_path(tid)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    wall = origin_ms / 1000.0 + start_ms / 1000.0 - 0.02
    open(path, "w").write(json.dumps({"entries": [
        {"requestId": "seed-1", "url": url, "type": "Fetch", "time": wall}]}))
    t0 = time.time()
    got, rc = jcli("wait", tid, "--network-idle", "--timeout", "3000ms")
    elapsed = time.time() - t0
    assert rc == 0, got
    assert elapsed < 2.5, f"resource timing did not clear the seed ({elapsed:.1f}s)"
    assert not os.path.exists(path)


def test_d4_old_document_seed_is_dropped(jcli, tab, net_server):
    tid = tab(f"{net_server}/empty.html")
    path = _net_path(tid)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "w").write(json.dumps({"entries": [
        {"requestId": "old-doc", "url": f"{net_server}/never-finishes",
         "type": "Fetch", "time": time.time() - 30}]}))
    t0 = time.time()
    got, rc = jcli("wait", tid, "--network-idle", "--timeout", "3000ms")
    elapsed = time.time() - t0
    assert rc == 0, got
    assert elapsed < 2.2, f"a seed from an old document kept wait going ({elapsed:.1f}s)"


def test_d4_garbage_and_stale_files_never_fail_wait(jcli, tab, net_server):
    tid = tab(f"{net_server}/empty.html")
    path = _net_path(tid)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    for content in ("{not json", json.dumps([1, "x", {"requestId": "x"}]),
                    json.dumps({"entries": [{"requestId": "old", "url": f"{net_server}/never",
                                             "type": "Fetch", "time": time.time() - 120}]})):
        open(path, "w").write(content)
        t0 = time.time()
        got, rc = jcli("wait", tid, "--network-idle", "--timeout", "3000ms")
        assert rc == 0, (content, got)
        assert time.time() - t0 < 2.2


def test_d4_stale_seed_never_makes_wait_exceed_its_timeout(jcli, tab, net_server):
    tid = tab(f"{net_server}/empty.html")
    path = _net_path(tid)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    url = f"{net_server}/never-finishes"
    open(path, "w").write(json.dumps({"entries": [
        {"requestId": "seed-x", "url": url, "type": "Fetch", "time": time.time()}]}))
    t0 = time.time()
    got, rc = jcli("wait", tid, "--network-idle", "--timeout", "900ms")
    elapsed = time.time() - t0
    assert rc == 1 and got["error"]["kind"] == "timeout", got
    assert url in got["error"]["message"] and "1 request" in got["error"]["message"], got
    assert 0.4 < elapsed < 2.5, f"wait timeout took {elapsed:.2f}s for a 0.9s budget"
    with contextlib.suppress(OSError):
        os.unlink(path)


# --- review findings -------------------------------------------------------
def _will_send(rid, url, loader="L1", frame="F", **kw):
    return {"method": "Network.requestWillBeSent", "params": {
        "requestId": rid, "loaderId": loader, "frameId": frame, "type": "Fetch", "wallTime": time.time(),
        "request": {"url": url, "method": "GET", "headers": {}}, **kw}}


def test_capture_har_has_the_cookies_that_were_really_sent(jcli, tab, net_server, tmp_path):
    tid = tab(f"{net_server}/empty.html")
    jcli("eval", tid, "document.cookie = 'sid=abc123; path=/'")
    har = tmp_path / "c.har"
    got, rc = jcli("capture", "--attach", tid, "--reload", "--har", str(har), "--quiet", "1", "--max", "10")
    assert rc == 0, got
    entry = json.loads(har.read_text())["log"]["entries"][0]
    sent = {h["name"].lower(): h["value"] for h in entry["request"]["headers"]}
    assert "sid=abc123" in sent.get("cookie", ""), sent


def test_requestlog_matches_request_extra_info_to_the_hop_it_belongs_to():
    log = netlog.RequestLog()
    red = {"url": "http://h/a", "status": 302, "headers": {"location": "/b"}}
    log.feed(_will_send("1", "http://h/a"))                       # this hop came from the cache: no extra info
    log.feed(_will_send("1", "http://h/b", redirectResponse=red, redirectHasExtraInfo=False))
    log.feed({"method": "Network.requestWillBeSentExtraInfo",
              "params": {"requestId": "1", "headers": {"Cookie": "b=1"}}})
    log.feed({"method": "Network.responseReceived", "params": {
        "requestId": "1", "type": "Fetch", "hasExtraInfo": True, "response": {"url": "http://h/b", "status": 200}}})
    first, second = log.all()
    assert "reqRawHeaders" not in first and second["reqRawHeaders"] == {"Cookie": "b=1"}


def test_capture_lists_a_request_that_never_got_an_answer(jcli, tab, net_server):
    tid = tab(f"{net_server}/empty.html")
    jcli("eval", tid, "setTimeout(() => { fetch('/slow?never'); fetch('/data.json?quick') }, 1500); 1")
    got, rc = jcli("capture", "--attach", tid, "--max", "3", "--quiet", "0.8")
    assert rc == 0, got
    seen = {t["url"].rsplit("/", 1)[1]: t for t in got["transactions"]}
    assert seen["data.json?quick"]["status"] == 200, got
    assert "not read" in seen["data.json?quick"]["note"], got
    assert seen["slow?never"]["status"] is None, got
    assert list(seen) == ["slow?never", "data.json?quick"], "in the order they were started"


def test_requestlog_that_keeps_nothing_stays_small():
    seen = []
    log = netlog.RequestLog(on_record=seen.append, keep=False)
    for i in range(500):
        rid = str(i)
        log.feed(_will_send(rid, "http://h/" + rid))
        log.feed({"method": "Network.requestWillBeSentExtraInfo", "params": {"requestId": rid, "headers": {}}})
        log.feed({"method": "Network.responseReceived", "params": {
            "requestId": rid, "type": "Fetch", "response": {"url": "http://h/" + rid, "status": 200}}})
        log.feed({"method": "Network.loadingFinished", "params": {"requestId": rid}})
    assert len(seen) == 500 and log.records == [] and log.open_count() == 0


def test_tracker_forgets_requests_of_a_document_that_is_gone():
    tr = netlog.RequestTracker()
    tr.feed(_will_send("old", "http://h/old", loader="L1", frame="F"))
    tr.feed(_will_send("new", "http://h/new", loader="L2", frame="F"))
    tr.navigated("F", "L2", main=True)
    assert tr.urls() == ["http://h/new"]


def test_tracker_forgets_requests_of_a_frame_or_worker_that_is_gone():
    tr = netlog.RequestTracker()
    tr.feed({**_will_send("w", "http://h/w"), "sessionId": "S1"})
    tr.feed(_will_send("p", "http://h/p"))
    tr.session_gone("S1")
    assert tr.urls() == ["http://h/p"]


def test_tracker_does_not_take_back_a_seed_it_saw_finish():
    tr = netlog.RequestTracker()
    tr.feed(_will_send("1", "http://h/1"))
    left = tr.entries()
    tr.feed({"method": "Network.loadingFinished", "params": {"requestId": "1"}})
    tr.seed(left)
    assert tr.count == 0


def test_wait_network_idle_after_a_frame_with_a_pending_request_is_removed(jcli, tab, net_server):
    tid = tab(f"{net_server}/empty.html")
    other = net_server.replace("127.0.0.1", "localhost")
    got, rc = jcli("run", "--target", tid,
                   "--step", f"eval 'document.body.innerHTML = `<iframe id=f src={other}/empty.html></iframe>`; 1'",
                   "--step", "wait --network-idle --timeout 5s",
                   "--step", f"eval 'document.getElementById(`f`).src = `{other}/slow?x`; 1'",
                   "--step", "eval 'document.getElementById(`f`).remove(); 1'",
                   "--step", "wait --network-idle --timeout 1500")
    assert rc == 0, got


def test_d4_a_request_of_a_same_origin_frame_that_finished_between_commands(jcli, tab, net_server):
    tid = tab(f"{net_server}/empty.html")
    jcli("eval", tid, "document.body.innerHTML = '<iframe id=f src=/empty.html></iframe>'; 1")
    assert jcli("wait", tid, "--network-idle", "--timeout", "5s")[1] == 0
    got, rc = jcli("eval", tid, "document.getElementById('f').contentWindow.fetch('/slow?inframe').then(r => r.text()); 1")
    assert rc == 0, got
    time.sleep(2.5)                                          # over before anyone is attached again
    got, rc = jcli("wait", tid, "--network-idle", "--timeout", "3s")
    assert rc == 0, got


@pytest.mark.parametrize("path", ["/data.json?unread", "/redir?unread"])
def test_a_fetch_whose_body_nobody_reads_does_not_keep_the_network_busy(jcli, tab, net_server, path):
    tid = tab(f"{net_server}/empty.html")
    got, rc = jcli("run", "--target", tid, "--step", f"eval 'fetch(`{path}`); 1'",
                   "--step", "wait --network-idle --timeout 5s")
    assert rc == 0, got
    jcli("eval", tid, f"fetch('{path}&2'); 1")
    got, rc = jcli("wait", tid, "--network-idle", "--timeout", "5s")
    assert rc == 0, got


def test_an_answered_fetch_of_unknown_length_is_over_after_a_silence():
    tr = netlog.RequestTracker()
    tr.UNREAD_S = 0.3
    tr.feed(_will_send("1", "http://h/1"))
    tr.feed({"method": "Network.responseReceived", "params": {
        "requestId": "1", "type": "Fetch", "response": {"url": "http://h/1", "status": 200, "headers": {}}}})
    tr.feed({"method": "Network.dataReceived", "params": {"requestId": "1", "dataLength": 9}})
    assert not tr.idle(0)
    time.sleep(0.4)
    assert tr.idle(0)
