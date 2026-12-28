"""Network request tracking across every session of a CDP connection.

`RequestLog` consumes CDP messages (plain dicts, as read from the socket) and
produces one record per request hop. A redirect reuses the `requestId`, so the
`requestWillBeSent` that carries `redirectResponse` closes the previous hop as
its own record — status, headers and `redirectURL` — before the next hop opens.
ExtraInfo events may arrive before or after their main event, once per hop and
in order; `hasExtraInfo` / `redirectHasExtraInfo` keep them matched to the hop
they belong to. Nothing here needs Chrome: tests feed recorded messages.

`RequestTracker` is the connection-lifetime in-flight table used by the idle
logic and by `wait --network-idle`; it is fed from the reader thread, keyed by
`requestId` whatever session the event came from, and never counts WebSocket,
EventSource, `data:` or `blob:` requests.
"""
import collections
import threading
import time


IGNORE_TYPES = {"WebSocket", "EventSource"}
_IGNORED_SCHEMES = ("data:", "blob:")


def _header(headers, name):
    """Case-insensitive header lookup in a CDP headers dict."""
    if not isinstance(headers, dict):
        return ""
    low = name.lower()
    for k, v in headers.items():
        if str(k).lower() == low:
            return v if isinstance(v, str) else str(v)
    return ""


def _ignored_url(url):
    return str(url or "").lower().startswith(_IGNORED_SCHEMES)


class RequestTracker:
    """In-flight requests of one connection, keyed by `requestId` across sessions."""

    IDLE_MS = 500

    def __init__(self):
        self._lock = threading.Lock()
        self.inflight = {}          # requestId -> {url, type, time, seeded?}
        self.last = time.time()
        self._ignored = set()       # requestIds known to be WebSocket/EventSource/data/blob

    def feed(self, m):
        """Consume one CDP message (called from the reader thread)."""
        method = m.get("method") or ""
        if not method.startswith("Network."):
            return
        p = m.get("params") or {}
        rid = p.get("requestId")
        if rid is None:
            return
        with self._lock:
            now = time.time()
            if method == "Network.requestWillBeSent":
                req = p.get("request") or {}
                typ = p.get("type") or ""
                url = req.get("url") or ""
                if typ in IGNORE_TYPES or _ignored_url(url) or rid in self._ignored:
                    self._ignored.add(rid)
                    self.inflight.pop(rid, None)
                    return
                self.inflight[rid] = {"url": url, "type": typ,
                                      "time": p.get("wallTime") or now}
                self.last = now
            elif method == "Network.responseReceived":
                typ = p.get("type") or ""
                if typ in IGNORE_TYPES:
                    self._ignored.add(rid)
                    self.inflight.pop(rid, None)
                    return
                if rid in self._ignored:
                    return
                ent = self.inflight.get(rid)
                resp = p.get("response") or {}
                if ent is not None:
                    if typ:
                        ent["type"] = typ
                    if resp.get("url"):
                        ent["url"] = resp["url"]
                self.last = now            # an id we never saw start still counts as activity
            elif method in ("Network.loadingFinished", "Network.loadingFailed"):
                if rid in self._ignored:
                    self._ignored.discard(rid)
                    return
                self.inflight.pop(rid, None)
                self.last = now
            elif method == "Network.webSocketCreated":
                self._ignored.add(rid)
                self.inflight.pop(rid, None)
            elif method == "Network.webSocketClosed":
                self._ignored.discard(rid)

    # -- seeds from a previous command (wait --network-idle) --------------------------
    def seed(self, entries):
        with self._lock:
            for e in entries or ():
                rid = str(e.get("requestId") or "")
                url = str(e.get("url") or "")
                if not rid or not url or rid in self.inflight or rid in self._ignored:
                    continue
                if _ignored_url(url):
                    continue
                self.inflight[rid] = {"url": url, "type": str(e.get("type") or ""),
                                      "time": float(e.get("time") or time.time()),
                                      "seeded": True}

    def seeded_entries(self):
        with self._lock:
            return [{"requestId": rid, **{k: v for k, v in ent.items() if k != "seeded"}}
                    for rid, ent in self.inflight.items() if ent.get("seeded")]

    def remove(self, rid):
        with self._lock:
            self.inflight.pop(rid, None)

    # -- reads -------------------------------------------------------------------------
    def entries(self):
        with self._lock:
            return [{"requestId": rid, "url": ent["url"], "type": ent.get("type", ""),
                     "time": ent.get("time", time.time())}
                    for rid, ent in self.inflight.items()]

    @property
    def count(self):
        with self._lock:
            return len(self.inflight)

    def urls(self, limit=5):
        with self._lock:
            out = []
            for ent in self.inflight.values():
                url = ent.get("url") or ""
                if url and url not in out:
                    out.append(url)
                if len(out) >= limit:
                    break
            return out

    def idle(self, idle_ms=IDLE_MS):
        with self._lock:
            return not self.inflight and (time.time() - self.last) * 1000 >= idle_ms


class _Hop:
    def __init__(self, rid):
        self.rid = rid
        self.rec = {"requestId": rid}
        self.published = False
        self.closed = False
        self.is_redirect = False
        self.finished = False
        self.body_asked = False
        self.failed = False
        self.finish_session = None


class RequestLog:
    """One record per request hop, across every session of a CDP connection.

    Call `feed(m)` for each message (Network, Target and everything else; other
    domains are ignored); newly published records are returned and accumulate in
    `records` in arrival order. `on_record(rec)` is called when a hop is first
    listed, and `on_body(rec, session_id)` when a finished hop wants its body
    fetched on `session_id` (the session where `loadingFinished` arrived).
    Redirect hops never ask for a body.
    """

    def __init__(self, on_record=None, on_body=None, main_frame_id=None):
        self.on_record = on_record
        self.on_body = on_body
        self.main_frame_id = main_frame_id
        self.records = []
        self._current = {}          # requestId -> open _Hop
        self._ws = {}               # requestId -> {"rec":..., "published": bool}
        self._sessions = {}         # sessionId -> {type, targetId, url, parentSession}
        self._targets = {}          # targetId -> target type
        self._pend_req = collections.defaultdict(collections.deque)
        self._pend_resp = collections.defaultdict(collections.deque)
        self._wait_req = collections.defaultdict(list)
        self._wait_resp = collections.defaultdict(list)

    # -- session attribution ------------------------------------------------------------
    def _kind(self, sid):
        info = self._sessions.get(sid) if sid else None
        if not info:
            return None
        t = info.get("type")
        if t == "iframe":
            return "iframe"
        if t in ("worker", "shared_worker", "service_worker", "worklet"):
            return "worker"
        return None

    def _attribute(self, rec, sid, p=None):
        kind = self._kind(sid)
        if not kind and p is not None:
            fid = p.get("frameId")
            if fid:
                if self._targets.get(fid) == "iframe":
                    kind = "iframe"
                elif self.main_frame_id and fid != self.main_frame_id:
                    kind = "iframe"
        if kind == "worker":
            rec["from"] = "worker"
        elif kind == "iframe" and rec.get("from") != "worker":
            rec["from"] = "iframe"

    def _drop_session(self, sid):
        self._sessions.pop(sid, None)
        for s, info in list(self._sessions.items()):
            if info.get("parentSession") == sid:
                self._drop_session(s)

    # -- publishing ---------------------------------------------------------------------
    def _publish(self, hop, out):
        if hop.published:
            return
        hop.published = True
        self.records.append(hop.rec)
        out.append(hop.rec)
        if self.on_record:
            try:
                self.on_record(hop.rec)
            except Exception:
                pass

    def _ws_publish(self, w, out):
        if w["published"]:
            return
        w["published"] = True
        self.records.append(w["rec"])
        out.append(w["rec"])
        if self.on_record:
            try:
                self.on_record(w["rec"])
            except Exception:
                pass

    # -- extra info matching ------------------------------------------------------------
    def _apply_req_extra(self, hop, headers):
        hop.rec["reqRawHeaders"] = headers

    def _apply_resp_extra(self, hop, item):
        hop.rec["respRawHeaders"] = item.get("headers")
        if item.get("statusCode") is not None:
            hop.rec["statusCode"] = item["statusCode"]

    def _want_req_extra(self, hop):
        dq = self._pend_req[hop.rid]
        if dq:
            self._apply_req_extra(hop, dq.popleft())
        else:
            self._wait_req[hop.rid].append(hop)

    def _want_resp_extra(self, hop):
        dq = self._pend_resp[hop.rid]
        if dq:
            self._apply_resp_extra(hop, dq.popleft())
        else:
            self._wait_resp[hop.rid].append(hop)

    def _on_req_extra(self, p):
        rid = p.get("requestId")
        waiting = self._wait_req.get(rid)
        if waiting:
            hop = waiting.pop(0)
            self._apply_req_extra(hop, p.get("headers"))
            if not waiting:
                self._wait_req.pop(rid, None)
        else:
            self._pend_req[rid].append(p.get("headers"))

    def _on_resp_extra(self, p):
        rid = p.get("requestId")
        item = {"headers": p.get("headers"), "statusCode": p.get("statusCode")}
        waiting = self._wait_resp.get(rid)
        if waiting:
            hop = waiting.pop(0)
            self._apply_resp_extra(hop, item)
            if not waiting:
                self._wait_resp.pop(rid, None)
        else:
            self._pend_resp[rid].append(item)

    # -- websocket ----------------------------------------------------------------------
    def _ws_entry(self, rid, sid, p):
        w = self._ws.get(rid)
        if w is None:
            rec = {"requestId": rid, "type": "WebSocket",
                   "req": {"url": p.get("url", ""), "method": "GET", "headers": {}},
                   "messages": {"sent": 0, "received": 0}, "wsMessages": []}
            self._attribute(rec, sid)
            w = {"rec": rec, "published": False}
            self._ws[rid] = w
        else:
            self._attribute(w["rec"], sid)
        return w

    def _on_ws(self, method, sid, p, out):
        rid = p.get("requestId")
        if rid is None:
            return
        if method == "Network.webSocketCreated":
            w = self._ws_entry(rid, sid, p)
            w["rec"]["req"]["url"] = p.get("url", "")
        elif method == "Network.webSocketWillSendHandshakeRequest":
            w = self._ws_entry(rid, sid, p)
            req = dict(w["rec"].get("req") or {})
            for k, v in (p.get("request") or {}).items():
                if v is not None or k == "headers":
                    req[k] = v
            req.setdefault("method", "GET")
            req.setdefault("headers", {})
            w["rec"]["req"] = req
            if p.get("wallTime") is not None:
                w["rec"]["wallTime"] = p.get("wallTime")
            self._attribute(w["rec"], sid)
        elif method == "Network.webSocketHandshakeResponseReceived":
            w = self._ws_entry(rid, sid, p)
            resp = p.get("response") or {}
            w["rec"]["resp"] = resp
            w["rec"]["statusCode"] = resp.get("status", 101) or 101
            self._attribute(w["rec"], sid)
            self._ws_publish(w, out)
        elif method in ("Network.webSocketFrameSent", "Network.webSocketFrameReceived"):
            w = self._ws.get(rid)
            if w is None:
                return
            sent = method.endswith("Sent")
            key = "sent" if sent else "received"
            w["rec"].setdefault("messages", {"sent": 0, "received": 0})[key] += 1
            fr = p.get("response") or {}
            w["rec"].setdefault("wsMessages", []).append({
                "type": "send" if sent else "receive",
                "time": p.get("timestamp", 0),
                "opcode": fr.get("opcode", 1),
                "data": fr.get("payloadData", ""),
            })
        elif method == "Network.webSocketFrameError":
            w = self._ws.get(rid)
            if w is not None:
                w["rec"]["bodyErr"] = p.get("errorMessage", "websocket error")

    # -- request hops -------------------------------------------------------------------
    def _on_request(self, sid, p, out):
        rid = p.get("requestId")
        if rid is None:
            return
        typ = p.get("type") or ""
        if typ == "WebSocket" or rid in self._ws:
            w = self._ws_entry(rid, sid, p)
            req = dict(w["rec"].get("req") or {})
            if p.get("request"):
                for k, v in p["request"].items():
                    if v is not None or k == "headers":
                        req[k] = v
            if not req.get("url") and p.get("documentURL"):
                req["url"] = ""
            req.setdefault("method", "GET")
            req.setdefault("headers", {})
            w["rec"]["req"] = req
            if p.get("type"):
                w["rec"]["type"] = "WebSocket"
            if p.get("wallTime") is not None:
                w["rec"]["wallTime"] = p.get("wallTime")
            return
        if p.get("redirectResponse") is not None:
            prev = self._current.get(rid)
            if prev is None:
                # attached after the first hop started: still list the redirect hop
                prev = _Hop(rid)
                red = p["redirectResponse"]
                prev.rec["req"] = {"url": red.get("url", ""), "method": "GET", "headers": {}}
                prev.rec["type"] = typ
            red = p["redirectResponse"]
            rec = prev.rec
            rec["resp"] = red
            rec["statusCode"] = red.get("status")
            nxt = (p.get("request") or {}).get("url") or ""
            rec["redirectURL"] = nxt or _header(red.get("headers"), "location")
            prev.is_redirect = True
            prev.closed = True
            if p.get("redirectHasExtraInfo"):
                self._want_resp_extra(prev)
            self._publish(prev, out)
        hop = _Hop(rid)
        rec = hop.rec
        rec["req"] = p.get("request") or {}
        rec["type"] = typ
        if p.get("wallTime") is not None:
            rec["wallTime"] = p.get("wallTime")
        self._attribute(rec, sid, p)
        if typ == "EventSource":
            rec["events"] = 0
        self._current[rid] = hop
        if p.get("hasExtraInfo"):
            self._want_req_extra(hop)

    def _on_response(self, sid, p, out):
        rid = p.get("requestId")
        if rid is None:
            return
        typ = p.get("type") or ""
        if typ == "WebSocket" or rid in self._ws:
            w = self._ws_entry(rid, sid, p)
            resp = p.get("response") or {}
            w["rec"]["resp"] = resp
            w["rec"]["statusCode"] = resp.get("status", 101) or 101
            self._attribute(w["rec"], sid)
            self._ws_publish(w, out)
            return
        hop = self._current.get(rid)
        resp = p.get("response") or {}
        if hop is None:
            hop = _Hop(rid)
            hop.rec["req"] = {"url": resp.get("url", ""), "method": "", "headers": {}}
            hop.rec["type"] = typ
            self._current[rid] = hop
        rec = hop.rec
        rec["resp"] = resp
        rec["statusCode"] = resp.get("status", rec.get("statusCode"))
        if not rec.get("type"):
            rec["type"] = typ
        if typ == "EventSource" or rec.get("type") == "EventSource":
            rec.setdefault("events", 0)
        self._attribute(rec, sid, p)
        if p.get("hasExtraInfo"):
            self._want_resp_extra(hop)
        self._publish(hop, out)
        if hop.finished:
            self._ask_body(hop)

    def _ask_body(self, hop):
        if hop.closed or hop.is_redirect or hop.body_asked:
            return
        typ = hop.rec.get("type") or ""
        if typ in IGNORE_TYPES:
            return
        if "resp" not in hop.rec:
            return
        hop.body_asked = True
        if self.on_body:
            try:
                self.on_body(hop.rec, hop.finish_session)
            except Exception:
                pass

    def _on_finish(self, sid, p, out):
        rid = p.get("requestId")
        if rid is None or rid in self._ws:
            return
        hop = self._current.get(rid)
        if hop is None or hop.closed:
            return
        hop.finished = True
        hop.finish_session = sid
        self._attribute(hop.rec, sid)
        if "resp" in hop.rec:
            self._ask_body(hop)

    def _on_failed(self, sid, p, out):
        rid = p.get("requestId")
        if rid is None or rid in self._ws:
            return
        hop = self._current.get(rid)
        if hop is None:
            hop = _Hop(rid)
            hop.rec["req"] = {"url": "", "method": "", "headers": {}}
            hop.rec["type"] = p.get("type") or ""
            self._current[rid] = hop
        hop.failed = True
        hop.rec["bodyErr"] = p.get("errorText", "failed")
        self._attribute(hop.rec, sid)
        self._publish(hop, out)

    # -- main entry point ---------------------------------------------------------------
    def feed(self, m):
        """Consume one CDP message; returns the hop records published by it."""
        out = []
        if not isinstance(m, dict) or m.get("id") is not None:
            return out
        method = m.get("method") or ""
        if not method:
            return out
        sid = m.get("sessionId")
        p = m.get("params") or {}
        if method == "Target.attachedToTarget":
            nsid = p.get("sessionId")
            ti = p.get("targetInfo") or {}
            if nsid:
                self._sessions[nsid] = {"type": ti.get("type", ""),
                                        "targetId": ti.get("targetId", ""),
                                        "url": ti.get("url", ""),
                                        "parentSession": sid}
                if ti.get("targetId"):
                    self._targets[ti["targetId"]] = ti.get("type", "")
        elif method == "Target.detachedFromTarget":
            if p.get("sessionId"):
                self._drop_session(p["sessionId"])
        elif method == "Network.requestWillBeSent":
            self._on_request(sid, p, out)
        elif method == "Network.requestWillBeSentExtraInfo":
            self._on_req_extra(p)
        elif method == "Network.responseReceived":
            self._on_response(sid, p, out)
        elif method == "Network.responseReceivedExtraInfo":
            self._on_resp_extra(p)
        elif method == "Network.loadingFinished":
            self._on_finish(sid, p, out)
        elif method == "Network.loadingFailed":
            self._on_failed(sid, p, out)
        elif method.startswith("Network.webSocket"):
            self._on_ws(method, sid, p, out)
        elif method == "Network.eventSourceMessageReceived":
            hop = self._current.get(p.get("requestId"))
            if hop is not None:
                rec = hop.rec
                rec["events"] = int(rec.get("events") or 0) + 1
                rec.setdefault("type", "EventSource")
        return out

    def record_for(self, rid):
        """The record for a requestId (open hop or WebSocket), or None."""
        hop = self._current.get(rid)
        if hop is not None:
            return hop.rec
        w = self._ws.get(rid)
        return w["rec"] if w else None


def ignored_for_idle(m, log=None):
    """True for WebSocket/EventSource traffic, which never resets a quiet timer."""
    if not isinstance(m, dict):
        return False
    method = m.get("method") or ""
    if method.startswith("Network.webSocket") or method == "Network.eventSourceMessageReceived":
        return True
    p = m.get("params") or {}
    if method in ("Network.requestWillBeSent", "Network.responseReceived"):
        if (p.get("type") or "") in IGNORE_TYPES:
            return True
    rid = p.get("requestId")
    if rid is not None and log is not None:
        rec = log.record_for(rid)
        if rec is not None and rec.get("type") in IGNORE_TYPES:
            return True
    return False
