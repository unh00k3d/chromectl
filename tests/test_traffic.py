"""Traffic and daemon lane: replay decoding/diffing and honest perf metrics."""
import base64
import contextlib
import gzip
import json
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from chromectl import cli as cx

from .conftest import free_port


def _raw_deflate(data):
    c = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return c.compress(data) + c.flush()


def _gzip_truncated(data):
    gz = gzip.compress(data)
    return gz[: max(2, int(len(gz) * 0.6))]


class _ReplayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    pages = {
        "/page": "<!doctype html><title>perf page</title><h1>Hello performance</h1><p>text</p>",
        "/page-zero-ttfb": (
            "<!doctype html><title>zero ttfb</title><h1>cached</h1><script>"
            "(() => { const orig = performance.getEntriesByType.bind(performance);"
            "performance.getEntriesByType = t => t === 'navigation'"
            " ? [{responseStart: 0}] : orig(t); })();</script>"
        ),
    }

    def log_message(self, *args):
        pass

    def _send(self, status, body=b"", headers=(), send_len=True):
        if isinstance(body, str):
            body = body.encode()
        self.send_response_only(status)
        for k, v in headers:
            self.send_header(k, v)
        if send_len:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self):
        self._send(200, b"hello", [("Content-Type", "text/plain")])

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in self.pages:
            return self._send(200, self.pages[path], [("Content-Type", "text/html; charset=utf-8")])
        if path == "/gzip":
            gz = gzip.compress(b"hello gzip")
            return self._send(200, gz, [("Content-Type", "text/plain"),
                                        ("Content-Encoding", "gzip")])
        if path == "/x-gzip":
            gz = gzip.compress(b"hello x-gzip")
            return self._send(200, gz, [("Content-Type", "text/plain"),
                                        ("Content-Encoding", "x-gzip")])
        if path == "/deflate":
            z = zlib.compress(b"hello deflate")
            return self._send(200, z, [("Content-Type", "text/plain"),
                                       ("Content-Encoding", "deflate")])
        if path == "/deflate-raw":
            z = _raw_deflate(b"hello raw deflate")
            return self._send(200, z, [("Content-Type", "text/plain"),
                                       ("Content-Encoding", "deflate")])
        if path == "/double":
            body = zlib.compress(gzip.compress(b"hello twice"))
            return self._send(200, body, [("Content-Type", "text/plain"),
                                          ("Content-Encoding", "gzip, deflate")])
        if path == "/bad-gzip":
            return self._send(200, b"this is not gzip at all",
                              [("Content-Type", "text/plain"),
                               ("Content-Encoding", "gzip")])
        if path == "/trunc-gzip":
            plain = bytes((32 + (i * 37) % 95) for i in range(2000))
            return self._send(200, _gzip_truncated(plain),
                              [("Content-Type", "text/plain"),
                               ("Content-Encoding", "gzip")])
        if path in ("/br", "/zstd"):
            enc = path[1:]
            return self._send(200, b"\x8b\x00\xffnot-decodable-\x01\x02",
                              [("Content-Type", "text/plain"),
                               ("Content-Encoding", enc)])
        if path == "/accept-encoding":
            val = self.headers.get("Accept-Encoding")
            return self._send(200, val if val is not None else "<none>",
                              [("Content-Type", "text/plain")])
        if path == "/charset/windows-1254":
            text = "İstanbul şğü"
            return self._send(200, text.encode("windows-1254"),
                              [("Content-Type", "text/plain; charset=windows-1254")])
        if path == "/charset/iso-8859-9":
            text = "İstanbul şğü"
            return self._send(200, text.encode("iso-8859-9"),
                              [("Content-Type", "text/plain; charset=iso-8859-9")])
        if path == "/charset/utf-16":
            text = "hello utf16 şğü"
            return self._send(200, text.encode("utf-16"),
                              [("Content-Type", "text/plain; charset=utf-16")])
        if path == "/charset/bad":
            return self._send(200, b"ok\xff",
                              [("Content-Type", "text/plain; charset=no-such-charset")])
        if path == "/chunked":
            self.send_response_only(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for chunk in (b"hello ", b"world"):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
            self.wfile.write(b"0\r\n\r\n")
            return
        if path == "/no-content":
            return self._send(204, b"", send_len=False)
        if path == "/not-modified":
            return self._send(304, b"", send_len=False)
        if path == "/dupes":
            return self._send(200, b"cookies",
                              [("Content-Type", "text/plain"),
                               ("Set-Cookie", "a=1; Path=/"),
                               ("Set-Cookie", "b=2; Path=/")])
        if path == "/gzip-same":
            gz = gzip.compress(b"same body")
            # All differing headers are the insignificant ones.
            return self._send(200, gz, [("Content-Type", "text/plain; charset=utf-8"),
                                        ("Content-Encoding", "gzip"),
                                        ("Date", "Mon, 28 Dec 2026 12:00:00 GMT")])
        if path == "/binary-same":
            return self._send(200, b"\x00\xffbinary\x01",
                              [("Content-Type", "application/octet-stream")])
        if path == "/slow":
            time.sleep(2)
            return self._send(200, b"finally", [("Content-Type", "text/plain")])
        if path in ("/vs-same", "/vs-diff", "/vs-binary"):
            cookie = self.headers.get("Cookie", "")
            is_bob = "user=bob" in cookie
            if path == "/vs-same":
                body = b"shared body"
                if is_bob:
                    return self._send(200, gzip.compress(body),
                                      [("Content-Type", "text/plain"),
                                       ("Content-Encoding", "gzip")])
                return self._send(200, body, [("Content-Type", "text/plain")])
            if path == "/vs-diff":
                body = b"bob body" if is_bob else b"alice body"
                return self._send(200, body, [("Content-Type", "text/plain")])
            # Both decode to the same lossy text, but the bytes differ.
            body = b"\xfe\xff" if is_bob else b"\xff\xfe"
            return self._send(200, body, [("Content-Type", "application/octet-stream")])
        return self._send(404, b"not found", [("Content-Type", "text/plain")])


@contextlib.contextmanager
def _replay_server():
    port = free_port()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), _ReplayHandler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def _req(tmp_path, base, path="/gzip", headers=(), body=None, name="req.txt", method="GET"):
    host = base.split("//", 1)[1]
    lines = [f"{method} {path} HTTP/1.1", f"Host: {host}"]
    lines += list(headers)
    text = "\r\n".join(lines) + "\r\n\r\n"
    if body is not None:
        text += body
    f = tmp_path / name
    f.write_text(text)
    return f


def _session(tmp_path, filename, value):
    f = tmp_path / filename
    f.write_text(json.dumps({
        "version": 1,
        "cookies": [{"name": "user", "value": value, "domain": "127.0.0.1", "path": "/"}],
        "origins": [],
    }))
    return f


def _har(tmp_path, base, path="/gzip-same", *, status=200, headers=None, body="same body",
         content_encoding=None, name="entry.har"):
    host = base.split("//", 1)[1]
    if headers is None:
        headers = [{"name": "Content-Type", "value": "text/plain; charset=utf-8"},
                   {"name": "Content-Length", "value": "999"},
                   {"name": "Date", "value": "Tue, 01 Jan 2020 00:00:00 GMT"}]
    content = {"text": body}
    if content_encoding:
        content["encoding"] = content_encoding
    har = {"log": {"version": "1.2", "entries": [{
        "request": {"method": "GET", "url": base + path,
                    "headers": [{"name": "Host", "value": host}]},
        "response": {"status": status, "headers": headers, "content": content},
    }]}}
    f = tmp_path / name
    f.write_text(json.dumps(har))
    return f


# --- replay: content-encoding -------------------------------------------------------
@pytest.mark.parametrize("path,want", [
    ("/gzip", "hello gzip"),
    ("/x-gzip", "hello x-gzip"),
    ("/deflate", "hello deflate"),
    ("/deflate-raw", "hello raw deflate"),
    ("/double", "hello twice"),
])
def test_replay_decodes_content_encoding(jcli, tmp_path, path, want):
    with _replay_server() as base:
        req = _req(tmp_path, base, path)
        got, rc = jcli("replay", "--burp", req, "--scheme", "http")
        assert rc == 0, got
        r = got["response"]
        assert r["body_preview"] == want, got
        assert r["bytes"] == len(want.encode())
        assert "encoded_bytes" in r and r["encoded_bytes"] > r["bytes"], got
        assert r["headers"]["Content-Encoding"], "response headers stay as received"


def test_replay_out_writes_the_decoded_body(jcli, tmp_path):
    with _replay_server() as base:
        req = _req(tmp_path, base, "/gzip")
        out = tmp_path / "out.bin"
        got, rc = jcli("replay", "--burp", req, "--scheme", "http", "--out", out)
        assert rc == 0, got
        assert out.read_bytes() == b"hello gzip"


def test_replay_keeps_an_undecodable_body_with_a_note(jcli, tmp_path):
    with _replay_server() as base:
        req = _req(tmp_path, base, "/bad-gzip")
        out = tmp_path / "out.bin"
        got, rc = jcli("replay", "--burp", req, "--scheme", "http", "--out", out)
        assert rc == 0, got
        r = got["response"]
        assert r["bytes"] == len(b"this is not gzip at all"), got
        assert got["note"] and "gzip" in got["note"], got
        assert "encoded_bytes" not in r
        assert out.read_bytes() == b"this is not gzip at all"


def test_replay_keeps_what_a_truncated_gzip_decodes(jcli, tmp_path):
    plain = bytes((32 + (i * 37) % 95) for i in range(2000))
    with _replay_server() as base:
        req = _req(tmp_path, base, "/trunc-gzip")
        got, rc = jcli("replay", "--burp", req, "--scheme", "http")
        assert rc == 0, got
        r = got["response"]
        assert 0 < r["bytes"] < len(plain), got
        assert got["note"] and "truncat" in got["note"].lower(), got
        assert r["body_preview"] == plain[:r["bytes"]].decode("ascii"), got


@pytest.mark.parametrize("path,enc", [("/br", "br"), ("/zstd", "zstd")])
def test_replay_never_shows_encoded_bytes_as_text(jcli, tmp_path, path, enc):
    with _replay_server() as base:
        req = _req(tmp_path, base, path)
        out = tmp_path / "out.bin"
        got, rc = jcli("replay", "--burp", req, "--scheme", "http", "--out", out)
        assert rc == 0, got
        r = got["response"]
        assert r["body_preview"] == f"<{r['bytes']} bytes, {enc}-encoded>", got
        assert enc in got["note"], got
        assert out.read_bytes() == b"\x8b\x00\xffnot-decodable-\x01\x02"


def test_replay_does_not_ask_for_encodings_it_cannot_decode(jcli, tmp_path):
    with _replay_server() as base:
        req = _req(tmp_path, base, "/accept-encoding",
                   headers=("Accept-Encoding: gzip, deflate, br, zstd",))
        got, rc = jcli("replay", "--burp", req, "--scheme", "http")
        assert rc == 0, got
        assert got["response"]["body_preview"] == "gzip, deflate", got
        adj = got.get("adjusted_headers")
        assert adj and adj[0]["name"].lower() == "accept-encoding", got
        assert adj[0]["from"] == "gzip, deflate, br, zstd"
        assert adj[0]["to"] == "gzip, deflate"


def test_replay_does_not_touch_an_accept_encoding_the_user_set(jcli, tmp_path):
    with _replay_server() as base:
        req = _req(tmp_path, base, "/accept-encoding",
                   headers=("Accept-Encoding: gzip, deflate, br",))
        got, rc = jcli("replay", "--burp", req, "--scheme", "http",
                       "--set-header", "Accept-Encoding: gzip, br")
        assert rc == 0, got
        assert got["response"]["body_preview"] == "gzip, br", got
        assert not got.get("adjusted_headers")


def test_replay_leaves_no_accept_encoding_alone_when_absent(jcli, tmp_path):
    with _replay_server() as base:
        req = _req(tmp_path, base, "/accept-encoding")
        got, rc = jcli("replay", "--burp", req, "--scheme", "http")
        assert rc == 0, got
        assert got["response"]["body_preview"] == "<none>", got
        assert not got.get("adjusted_headers")


# --- replay: charset and HTTP details -----------------------------------------------
@pytest.mark.parametrize("path,want", [
    ("/charset/windows-1254", "İstanbul şğü"),
    ("/charset/iso-8859-9", "İstanbul şğü"),
    ("/charset/utf-16", "hello utf16 şğü"),
    ("/charset/bad", "ok\ufffd"),
])
def test_replay_decodes_text_with_the_response_charset(jcli, tmp_path, path, want):
    with _replay_server() as base:
        req = _req(tmp_path, base, path)
        got, rc = jcli("replay", "--burp", req, "--scheme", "http")
        assert rc == 0, got
        assert got["response"]["body_preview"] == want, got


@pytest.mark.parametrize("path,args,want_status", [
    ("/head", ["--method", "HEAD"], 200),
    ("/no-content", [], 204),
    ("/not-modified", [], 304),
])
def test_replay_reads_no_body_as_empty(jcli, tmp_path, path, args, want_status):
    with _replay_server() as base:
        req = _req(tmp_path, base, path)
        got, rc = jcli("replay", "--burp", req, "--scheme", "http", *args)
        assert rc == 0, got
        assert got["response"]["status"] == want_status, got
        assert got["response"]["bytes"] == 0 and got["response"]["body_preview"] == ""


def test_replay_reads_a_chunked_response(jcli, tmp_path):
    with _replay_server() as base:
        req = _req(tmp_path, base, "/chunked")
        got, rc = jcli("replay", "--burp", req, "--scheme", "http")
        assert rc == 0, got
        assert got["response"]["body_preview"] == "hello world"
        assert got["response"]["bytes"] == 11


def test_replay_keeps_duplicate_response_headers(jcli, tmp_path):
    with _replay_server() as base:
        req = _req(tmp_path, base, "/dupes")
        got, rc = jcli("replay", "--burp", req, "--scheme", "http")
        assert rc == 0, got
        h = got["response"]["headers"]
        cookies = h["Set-Cookie"]
        assert cookies == ["a=1; Path=/", "b=2; Path=/"], got
        assert isinstance(h["Content-Type"], str)


def test_replay_timeout_has_kind_timeout(jcli, tmp_path):
    with _replay_server() as base:
        req = _req(tmp_path, base, "/slow")
        got, rc = jcli("replay", "--burp", req, "--scheme", "http", "--timeout", "0.3")
        assert rc == 1 and got["ok"] is False, got
        assert got["error"]["kind"] == "timeout", got


def test_replay_refused_connection_has_kind_connection(jcli, tmp_path):
    port = free_port()
    req = _req(tmp_path, f"http://127.0.0.1:{port}", "/")
    got, rc = jcli("replay", "--burp", req, "--scheme", "http", "--timeout", "2")
    assert rc == 1 and got["ok"] is False, got
    assert got["error"]["kind"] == "connection", got


# --- replay: diff and identity -------------------------------------------------------
def test_replay_diff_decodes_har_base64_and_ignores_transport_headers(jcli, tmp_path):
    with _replay_server() as base:
        har = _har(tmp_path, base, "/gzip-same",
                   body=base64.b64encode(b"same body").decode(), content_encoding="base64")
        got, rc = jcli("replay", "--har", har, "--diff")
        assert rc == 0, got
        d = got["diff"]
        assert d["body"]["identical"] is True, got
        assert d["body"]["baseline_bytes"] == len(b"same body")
        assert d["body"]["replay_bytes"] == len(b"same body")
        assert d["significant"] is False, got
        # the differences are still listed
        h = d["headers"]
        assert h["added"] or h["changed"] or h["removed"], got


def test_replay_diff_is_significant_for_a_real_differences(jcli, tmp_path):
    with _replay_server() as base:
        har = _har(tmp_path, base, "/gzip-same", body="something else entirely")
        got, rc = jcli("replay", "--har", har, "--diff")
        assert rc == 0, got
        assert got["diff"]["body"]["identical"] is False
        assert got["diff"]["significant"] is True, got


def test_replay_diff_significant_for_another_header(jcli, tmp_path):
    with _replay_server() as base:
        headers = [{"name": "Content-Type", "value": "text/plain; charset=utf-8"},
                   {"name": "Content-Encoding", "value": "gzip"},
                   {"name": "Date", "value": "Mon, 28 Dec 2026 12:00:00 GMT"},
                   {"name": "X-Extra", "value": "different"}]
        har = _har(tmp_path, base, "/gzip-same", headers=headers)
        got, rc = jcli("replay", "--har", har, "--diff")
        assert rc == 0, got
        assert got["diff"]["body"]["identical"] is True
        assert got["diff"]["significant"] is True, got


def test_replay_vs_compares_decoded_bodies(jcli, tmp_path):
    alice = _session(tmp_path, "alice.json", "alice")
    bob = _session(tmp_path, "bob.json", "bob")
    with _replay_server() as base:
        req = _req(tmp_path, base, "/vs-same")
        got, rc = jcli("replay", "--burp", req, "--scheme", "http",
                       "--as", alice, "--vs", bob)
        assert rc == 0, got
        assert got["response"]["body_preview"] == "shared body", got
        d = got["diff"]
        assert d["body"]["identical"] is True, got
        assert d["significant"] is False, got


def test_replay_vs_reports_different_bodies(jcli, tmp_path):
    alice = _session(tmp_path, "alice.json", "alice")
    bob = _session(tmp_path, "bob.json", "bob")
    with _replay_server() as base:
        req = _req(tmp_path, base, "/vs-diff")
        got, rc = jcli("replay", "--burp", req, "--scheme", "http",
                       "--as", alice, "--vs", bob)
        assert rc == 0, got
        assert got["response"]["body_preview"] == "alice body"
        d = got["diff"]
        assert d["body"]["identical"] is False
        assert d["significant"] is True, got
        assert "alice body" in got["diff"]["body"]["unified"]
        assert "bob body" in got["diff"]["body"]["unified"]


def test_replay_vs_compares_binary_bytes_without_a_text_diff(jcli, tmp_path):
    alice = _session(tmp_path, "alice.json", "alice")
    bob = _session(tmp_path, "bob.json", "bob")
    with _replay_server() as base:
        req = _req(tmp_path, base, "/vs-binary")
        got, rc = jcli("replay", "--burp", req, "--scheme", "http",
                       "--as", alice, "--vs", bob)
        assert rc == 0, got
        d = got["diff"]
        assert d["body"]["identical"] is False, got
        assert d["body"]["unified"] == "", got
        assert d["significant"] is True, got


# --- perf ----------------------------------------------------------------------------
def test_perf_reports_unmeasured_metrics_as_null(jcli):
    with _replay_server() as base:
        got, rc = jcli("perf", base + "/page", "--wait", "0.2")
        assert rc == 0, got
        assert got["loaded"] is True
        m = got["metrics"]
        assert m["FCP"]["value"] > 0 and m["TTFB"]["value"] > 0, got
        assert m["LCP"]["value"] > 0, got
        assert m["CLS"] == {"value": 0, "unit": "", "rating": "good"}, got
        assert m["INP"] == {"value": None, "unit": "ms", "rating": "not-measured"}, got


def test_perf_table_says_not_measured(cli):
    with _replay_server() as base:
        p = cli("perf", base + "/page", "--wait", "0.2")
        assert p.returncode == 0, p.stderr
        assert "not measured" in p.stdout, p.stdout


def test_perf_attach_without_reload_measures_buffered_metrics(jcli, tab):
    with _replay_server() as base:
        tid = tab(base + "/page")
        time.sleep(0.3)
        got, rc = jcli("perf", "--attach", tid, "--wait", "0.2")
        assert rc == 0, got
        m = got["metrics"]
        assert m["FCP"]["value"] and m["FCP"]["value"] > 0, got
        assert m["TTFB"]["value"] and m["TTFB"]["value"] > 0, got
        assert m["LCP"]["value"] and m["LCP"]["value"] > 0, got
        assert m["INP"]["value"] is None and m["INP"]["rating"] == "not-measured", got
        assert got["loaded"] is True
        assert got["note"] and "buffered" in got["note"] and "INP" in got["note"], got


def test_perf_attach_leaves_no_collector_behind(jcli, tab):
    with _replay_server() as base:
        tid = tab(base + "/page")
        got, rc = jcli("perf", "--attach", tid, "--wait", "0.2")
        assert rc == 0, got
        left, rc = jcli("eval", tid, "[typeof window.__v, typeof window.__vitals]")
        assert rc == 0 and left == ["undefined", "undefined"], left
        got, rc = jcli("reload", tid)
        assert rc == 0, got
        left, rc = jcli("eval", tid, "[typeof window.__v, typeof window.__vitals]")
        assert rc == 0 and left == ["undefined", "undefined"], left


def test_perf_attach_with_reload_removes_its_new_document_script(jcli, tab):
    with _replay_server() as base:
        tid = tab(base + "/page")
        got, rc = jcli("perf", "--attach", tid, "--reload", "--wait", "0.2")
        assert rc == 0, got
        left, rc = jcli("eval", tid, "[typeof window.__v, typeof window.__vitals]")
        assert rc == 0 and left == ["undefined", "undefined"], left
        got, rc = jcli("reload", tid)
        assert rc == 0, got
        left, rc = jcli("eval", tid, "[typeof window.__v, typeof window.__vitals]")
        assert rc == 0 and left == ["undefined", "undefined"], left


def test_perf_does_not_rate_zero_ttfb_as_good(jcli):
    with _replay_server() as base:
        got, rc = jcli("perf", base + "/page-zero-ttfb", "--wait", "0.2")
        assert rc == 0, got
        assert got["metrics"]["TTFB"] == {"value": None, "unit": "ms",
                                          "rating": "not-measured"}, got


def test_perf_fails_on_a_page_that_did_not_load(jcli):
    refused = f"http://127.0.0.1:{free_port()}/"
    got, rc = jcli("perf", refused, "--wait", "0.1")
    assert rc == 1 and got["ok"] is False, got
    assert got["error"]["kind"] == "navigation-failed", got
    got, rc = jcli("perf", "https://no-such-host.invalid/", "--wait", "0.1")
    assert rc == 1 and got["ok"] is False, got
    assert got["error"]["kind"] == "navigation-failed", got


def test_perf_attach_fails_on_an_error_page(jcli, tab):
    with _replay_server() as base:
        tid = tab(base + "/page")
        refused = f"http://127.0.0.1:{free_port()}/"
        got, rc = jcli("goto", tid, refused)
        assert rc == 1 and got["error"]["kind"] == "navigation-failed", got
        got, rc = jcli("perf", "--attach", tid, "--wait", "0.1")
        assert rc == 1 and got["ok"] is False, got
        assert got["error"]["kind"] == "navigation-failed", got


# --- diff of a HAR body, which Chrome stores as text whatever the charset was -------
def test_diff_compares_a_har_text_body_with_the_decoded_response():
    har = {"status": 200, "headers": {"Content-Type": "text/html; charset=windows-1254"}, "body": "İşlem"}
    live = {"status": 200, "headers": dict(har["headers"]), "body": "İşlem".encode("windows-1254")}
    diff = cx._diff_responses(har, live)
    assert diff["body"]["identical"] is True and diff["significant"] is False, diff


def test_svg_is_text():
    assert not cx._is_binary(b"<svg/>", {"content-type": "image/svg+xml"})
