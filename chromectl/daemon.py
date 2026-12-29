"""chromectl daemon — a resident process that holds warm CDP connections.

The plain CLI pays ~100ms of Python interpreter+import boot and a fresh
discovery+attach on *every* invocation. The daemon pays that once: it runs the
same command dispatch as the CLI (via `cli.dispatch`) over one long-lived
process, keeping the connection pool warm between requests. A client sends an
argv, the daemon runs it and returns the captured stdout/stderr and exit code.

Transport is a user-only Unix socket with a trivial newline-delimited JSON
protocol — one request object per line in, one response object per line out.
That same framing is the seam for the future RPC/stream use (an agent holding
one connection and issuing many commands, boot paid zero times per command).

Requests:
    {"op": "ping"}                      -> {"ok": true}
    {"op": "status"}                    -> {"ok": true, "pid", "version", "uptime", ...}
    {"op": "shutdown"}                  -> {"ok": true, "shutdown": true}; server exits
    {"op": "subscribe", "backlog": N}   -> a stream of {"event": ...} lines (live
                                           capture events) until the client hangs up
    {"argv": ["eval", "t", "1+1", "--json"]}
        -> {"ok": bool, "code": int, "stdout": str, "stderr": str}
        -> {"ok": true, "passthrough": true}   for a non-routable command; the
           client (cx) runs it locally instead of in the daemon
"""
import collections
import contextlib
import io
import json
import os
import queue
import socket
import sys
import threading
import time

from . import netlog

_DIR = os.path.expanduser("~/.chromectl")
SOCK = os.path.join(_DIR, "daemon.sock")
PIDFILE = os.path.join(_DIR, "daemon.pid")

# Set True inside the resident daemon process; commands that need to hold state
# between calls (the capture buffer) check it and refuse to run locally.
_IN_DAEMON = False

# Per-command thread-local output buffers. One proxy is installed on sys.stdout and
# sys.stderr while serving; a command thread's writes land in its own StringIO,
# while any other thread (including threads a command started) uses the real stream.
_OUT_TLS = threading.local()


class _StreamProxy:
    def __init__(self, real, slot):
        self._real = real
        self._slot = slot

    def _target(self):
        buf = getattr(_OUT_TLS, self._slot, None)
        return buf if buf is not None else self._real

    def write(self, s):
        return self._target().write(s)

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def flush(self):
        t = self._target()
        with contextlib.suppress(Exception):
            t.flush()

    def isatty(self):
        t = self._target()
        return t.isatty() if hasattr(t, "isatty") else False

    def __getattr__(self, name):
        return getattr(self._real, name)

# Commands that stream/block (run until Ctrl-C or --max) or manage OS processes:
# these must run in their own process, never inside the shared daemon loop.
NON_ROUTABLE = {
    "watch", "console", "logs", "intercept", "capture", "dialog", "repl",
    "run", "start", "stop", "daemon", "heapsnapshot", "heap", "download",
    # about the caller's own installation, PATH and terminal (client/cx/main.go knows these too)
    "client", "setup", "doctor", "completion", "upgrade", "uninstall",
}


# --------------------------------------------------------------------------
# wire protocol (both ends) — one JSON object per line over a buffered file.
# A makefile handles framing correctly across many messages on one connection,
# which is what the persistent stream (Client, and the server loop) relies on.
# --------------------------------------------------------------------------
def _send(f, obj):
    f.write((json.dumps(obj) + "\n").encode())
    f.flush()


def _recv(f):
    """Read one message, or None at EOF (a clean disconnect)."""
    line = f.readline()
    return json.loads(line) if line.strip() else None


@contextlib.contextmanager
def _dial(timeout=30):
    """A short-lived connection for one request/response (the CLI-side helpers)."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(SOCK)
    f = s.makefile("rwb")
    try:
        yield f
    finally:
        with contextlib.suppress(Exception):
            f.close()
        s.close()


# --------------------------------------------------------------------------
# client side
# --------------------------------------------------------------------------
class Client:
    """A resident connection to the daemon: connect once, call many times.

    This is the pattern the daemon exists for — a long-lived agent that issues
    many commands pays the Python boot zero times per command and skips even the
    per-call socket setup:

        with Client() as c:
            c.call(["open", "https://target"])
            c.call(["replay", "--burp", "req.txt", "--as", "a.json", "--json"])
    """

    def __init__(self, timeout=None):
        if not is_running():
            raise ConnectionError("no daemon running (start it: chromectl daemon start)")
        self._s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._s.settimeout(timeout)
        self._s.connect(SOCK)
        self._f = self._s.makefile("rwb")

    def call(self, argv):
        """Run one command; return {ok, code, stdout, stderr}."""
        _send(self._f, {"argv": list(argv), "cwd": os.getcwd()})
        resp = _recv(self._f)
        if resp is None:
            raise ConnectionError("the daemon stopped before it answered; the command may "
                                  "or may not have run")
        return resp

    def close(self):
        with contextlib.suppress(Exception):
            self._f.close()
            self._s.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def is_running():
    """True iff a daemon answers on the socket (a stale socket file → False)."""
    if not os.path.exists(SOCK):
        return False
    try:
        with _dial(timeout=2) as f:
            _send(f, {"op": "ping"})
            return bool((_recv(f) or {}).get("ok"))
    except OSError:
        return False


def route(argv):
    """Forward one argv to the daemon; print its output; return its exit code, or None
    when the command has to run in the caller's own process."""
    with _dial(timeout=None) as f:          # the command has its own time limits
        _send(f, {"argv": list(argv), "cwd": os.getcwd()})
        try:
            resp = _recv(f)
        except (OSError, ValueError):
            resp = None
    if resp is None:                        # not a success, and not safe to repeat
        import chromectl.cli as cli
        raise cli.UserError("the daemon stopped before it answered; the command may or may "
                            "not have run", "connection")
    if resp.get("passthrough"):
        return None
    sys.stdout.write(resp.get("stdout", ""))
    sys.stderr.write(resp.get("stderr", ""))
    return int(resp.get("code", 0))


def status():
    if not is_running():
        return {"ok": True, "running": False}
    with _dial() as f:
        _send(f, {"op": "status"})
        st = _recv(f) or {}
    st["running"] = True
    return st


def _is_daemon(pid):
    """Is this process a chromectl daemon? After a crash or a reboot the number in the
    pidfile can belong to anything."""
    import subprocess
    try:
        p = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True)
    except OSError:                                # no ps: better a daemon too many
        return False
    return "chromectl" in p.stdout and "daemon" in p.stdout


def stop():
    """Ask the daemon to shut down; fall back to signalling the pidfile."""
    if is_running():
        try:
            with _dial() as f:
                _send(f, {"op": "shutdown"})
                _recv(f)
            return True
        except OSError:
            pass
    if os.path.exists(PIDFILE):
        try:
            pid = int(open(PIDFILE).read().strip())
            if _is_daemon(pid):
                os.kill(pid, 15)
                return True
        except (OSError, ValueError):
            pass
    return False


def spawn_background():
    """Start the daemon in a detached process and wait for it to answer."""
    import subprocess
    if is_running():
        import chromectl.cli as cli
        raise cli.UserError("daemon already running", "exists")
    os.makedirs(_DIR, exist_ok=True)
    log = open(os.path.join(_DIR, "daemon.log"), "a")
    proc = subprocess.Popen(
        [sys.executable, "-m", "chromectl", "daemon", "start", "--foreground"],
        stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
    for _ in range(50):                     # up to ~5s for the socket to come up
        if is_running():
            return proc.pid
        time.sleep(0.1)
    import chromectl.cli as cli
    raise cli.UserError("daemon did not come up (see ~/.chromectl/daemon.log)",
                        "launch-failed")


# --------------------------------------------------------------------------
# capture ring buffer — a resident, always-on tap on a target's network traffic.
# One capture per (instance, tab): each has its own CDP connection and ring, so
# several tabs can be watched at once. `_capture_loop` appends through the
# thread-aware `_BUFFER` router to the ring belonging to the current capture
# thread; `buffer list/stop` and `replay --last` select the addressed instance's
# most recently started buffer, or the named tab's buffer.
# --------------------------------------------------------------------------
_LEGACY_BUFFER = collections.deque(maxlen=1000)
_CAP_TLS = threading.local()


class _BufferRouter:
    """The module-global `_BUFFER` seen by `_capture_loop`: per-thread routing."""

    def append(self, tx):
        cap = getattr(_CAP_TLS, "cap", None)
        if cap is None:
            _LEGACY_BUFFER.append(tx)
            return
        with cap.lock:
            cap.ring.append(tx)

    def __iter__(self):
        return iter(_LEGACY_BUFFER)

    def __len__(self):
        return len(_LEGACY_BUFFER)


_BUFFER = _BufferRouter()
_BUFFER_LOCK = threading.RLock()
_CAPTURE_LOCK = threading.RLock()
_CAPTURES = {}                  # (host, port, target_id) -> _Capture
_STOPPED = {}                   # stopped/closed captures kept for list / --last
_SUBSCRIBERS = set()            # live subscriber queues, fed by the capture loop
_SUB_LOCK = threading.Lock()


class _Capture:
    def __init__(self, host, port, target, maxlen):
        self.host, self.port = host, port
        self.id = target.get("id", "")
        self.target = target.get("url", "")
        self.maxlen = maxlen
        self.ring = collections.deque(maxlen=maxlen)
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.cdp = None
        self.thread = None
        self.started = time.time()
        self.state = "running"          # running | stopped | closed
        self.reason = None

    @property
    def key(self):
        return (self.host, self.port, self.id)


def _compact(rid, r):
    req = r.get("req", {})
    if "requestId" in r:                     # a RequestLog hop record
        resp = r.get("resp") or {}
        status = r.get("statusCode")
        if status is None:
            status = resp.get("status")
        mime = resp.get("mimeType")
        ts = r.get("wallTime")
    else:                                    # the old flat daemon record
        status, mime, ts = r.get("status"), r.get("mime"), r.get("ts")
    tx = {"id": rid, "ts": ts, "type": r.get("type"),
          "method": req.get("method"), "url": req.get("url"),
          "status": status, "mime": mime,
          "headers": req.get("headers", {}), "body": req.get("postData")}
    if r.get("from"):
        tx["from"] = r["from"]
    if r.get("type") == "WebSocket":
        tx["messages"] = dict(r.get("messages") or {})
    if r.get("type") == "EventSource":
        tx["events"] = int(r.get("events") or 0)
    return tx


def _publish(tx):
    """Fan a recorded transaction out to live subscribers. Never blocks the
    capture loop — a slow/dead subscriber's queue just drops on overflow."""
    with _SUB_LOCK:
        subs = list(_SUBSCRIBERS)
    for q in subs:
        with contextlib.suppress(queue.Full):
            q.put_nowait(tx)


def _capture_loop(conn, stop, main_frame_id=None):
    def publish(rec):
        tx = _compact(rec.get("requestId", ""), rec)
        with _BUFFER_LOCK:
            _BUFFER.append(tx)
        _publish(tx)

    log = netlog.RequestLog(on_record=publish, main_frame_id=main_frame_id, keep=False)
    while not stop.is_set():
        m = conn.buf.pop(0) if conn.buf else None
        if m is None:
            try:
                m = conn.q.get(timeout=0.3)
            except queue.Empty:
                continue
        if isinstance(m, dict) and "__error__" in m:   # the tapped tab went away
            break
        log.feed(m)


def _capture_thread(cap, conn):
    _CAP_TLS.cap = cap
    try:
        _capture_loop(conn, cap.stop, cap.id)
    except Exception:
        pass
    finally:
        _CAP_TLS.cap = None
        with cap.lock:
            if cap.state == "running":
                cap.state = "closed"
                cap.reason = "tab closed"
        with contextlib.suppress(Exception):
            conn.close()


def _host_port(host, port):
    return str(host or "localhost"), int(port)


def _matches_instance(cap, host, port):
    if host is None and port is None:
        return True
    if host is None or port is None:
        return False
    return (cap.host, cap.port) == _host_port(host, port)


def _select_capture(host=None, port=None, target=None, include_stopped=True):
    """The addressed tab's capture, else the instance's most recently started one."""
    tid = None
    if target:
        try:
            import chromectl.cli as cli
            tid = cli.resolve(host, port, target).get("id")
        except Exception:
            tid = None

    def matches(cap):
        if not _matches_instance(cap, host, port):
            return False
        if not target:
            return True
        if tid and cap.id == tid:
            return True
        return (cap.id.startswith(str(target))
                or str(target).lower() in (cap.target or "").lower())

    with _CAPTURE_LOCK:
        pools = [list(_CAPTURES.values())]
        if include_stopped:
            pools.append(list(_STOPPED.values()))
        for pool in pools:
            cands = [c for c in pool if matches(c)]
            if cands:
                return max(cands, key=lambda c: c.started)
    return None


def has_capture(host, port, target):
    return _select_capture(host, port, target) is not None


def _tx_summary(items, maxn=None):
    rows = [{"i": i, "method": x["method"], "url": x["url"],
             "status": x["status"], "type": x["type"]}
            for i, x in enumerate(items)]
    return rows[-maxn:] if maxn is not None else rows


def _has_running_capture():
    with _CAPTURE_LOCK:
        return any(c.state == "running" for c in _CAPTURES.values())


def _prune_captures(keep=10):
    """Drop the oldest captures that ended; a long-lived daemon would keep them all."""
    ended = [(d, k, c) for d in (_CAPTURES, _STOPPED) for k, c in d.items()
             if c.state != "running"]
    ended.sort(key=lambda x: x[2].started, reverse=True)
    for d, k, _ in ended[keep:]:
        d.pop(k, None)


def buffer_start(host, port, target, maxlen=1000):
    import chromectl.cli as cli
    if not _IN_DAEMON:
        raise cli.UserError("the capture buffer needs the daemon "
                            "(chromectl daemon start; then --daemon)", "bad-args")
    h, p = _host_port(host, port)
    t = cli.resolve(host, port, target)
    key = (h, p, t.get("id", ""))
    with _CAPTURE_LOCK:
        existing = _CAPTURES.get(key)
        if existing is not None and existing.state == "running":
            raise cli.UserError("a capture buffer is already running on that tab "
                                "(buffer stop first)", "exists")
        _CAPTURES.pop(key, None)
        _STOPPED.pop(key, None)
    conn = cli.CDP(cli._target_ws(t))
    try:
        conn.target_id = t.get("id")
        conn.start_network(wait=True)           # also attaches cross-origin frames/workers
    except BaseException:
        with contextlib.suppress(Exception):
            conn.close()
        raise
    cap = _Capture(h, p, t, maxlen)
    cap.cdp = conn
    th = threading.Thread(target=_capture_thread, args=(cap, conn), daemon=True,
                          name=f"capture-{h}-{p}-{cap.id}")
    cap.thread = th
    with _CAPTURE_LOCK:
        existing = _CAPTURES.get(key)
        if existing is not None and existing.state == "running":
            with contextlib.suppress(Exception):
                conn.close()
            raise cli.UserError("a capture buffer is already running on that tab "
                                "(buffer stop first)", "exists")
        _CAPTURES[key] = cap
        _prune_captures()
    th.start()
    return {"target": cap.target, "id": cap.id, "maxlen": maxlen,
            "instance": f"{h}:{p}"}


def _stop_one(cap):
    with cap.lock:
        if cap.state == "running":
            cap.state = "stopped"
    cap.stop.set()
    with contextlib.suppress(Exception):
        cap.cdp.call("Network.disable", timeout=5)
    with contextlib.suppress(Exception):
        cap.cdp.close()
    return {"stopped": True, "target": cap.target, "id": cap.id,
            "instance": f"{cap.host}:{cap.port}"}


def buffer_stop(host=None, port=None, target=None):
    if host is None and port is None and target is None:
        with _CAPTURE_LOCK:
            caps = list(_CAPTURES.values())
            _CAPTURES.clear()
            for c in caps:
                _STOPPED[c.key] = c
        if not caps:
            return {"stopped": False}
        last = None
        for c in caps:
            last = _stop_one(c)
        return last
    cap = _select_capture(host, port, target, include_stopped=False)
    if cap is None:
        return {"stopped": False}
    with _CAPTURE_LOCK:
        _CAPTURES.pop(cap.key, None)
        _STOPPED[cap.key] = cap
    return _stop_one(cap)


def buffer_list(maxn=50, host=None, port=None, target=None):
    if isinstance(_BUFFER, collections.deque):       # legacy/test direct-ring mode
        with _BUFFER_LOCK:
            items = list(_BUFFER)
        return {"running": False, "state": "legacy", "closed": False, "target": None,
                "id": None, "instance": None, "maxlen": None, "count": len(items),
                "transactions": _tx_summary(items, maxn)}
    cap = _select_capture(host, port, target)
    if cap is None:
        return {"running": False, "state": "none", "closed": False, "reason": None,
                "target": None, "id": None, "instance": None, "maxlen": None,
                "count": 0, "transactions": []}
    with cap.lock:
        if (cap.state == "running" and cap.thread is not None
                and cap.thread.ident is not None and not cap.thread.is_alive()):
            cap.state, cap.reason = "closed", "tab closed"
        items = list(cap.ring)
        state, reason = cap.state, cap.reason
    return {"running": state == "running", "state": state, "closed": state == "closed",
            "reason": reason, "target": cap.target, "id": cap.id,
            "instance": f"{cap.host}:{cap.port}", "maxlen": cap.maxlen,
            "count": len(items), "transactions": _tx_summary(items, maxn)}


def buffer_get(index, host=None, port=None, target=None):
    """Return the full record at index (negative counts from the end)."""
    if isinstance(_BUFFER, collections.deque):       # legacy/test direct-ring mode
        with _BUFFER_LOCK:
            items = list(_BUFFER)
    else:
        cap = _select_capture(host, port, target)
        if cap is None:
            return None
        with cap.lock:
            items = list(cap.ring)
    if not items:
        return None
    try:
        return items[index]
    except IndexError:
        return None


def subscribe(backlog=0, max_seconds=0):
    """Client-side live stream: yield the daemon's capture events as they happen.

    The real-time seam for a resident agent — open it once and react to each
    request as it is seen, no polling:

        for ev in subscribe():
            if ev["event"] == "request" and "/api/" in ev["tx"]["url"]:
                ...                       # e.g. replay it as another identity

    Yields the {"event": "subscribed", ...} confirmation first, then a
    {"event": "request", "tx": {...}} per request. Stops after max_seconds
    (0 = until the caller breaks or the daemon stops)."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(SOCK)
    f = s.makefile("rwb")
    deadline = (time.time() + max_seconds) if max_seconds else None
    try:
        _send(f, {"op": "subscribe", "backlog": int(backlog)})
        while True:
            if deadline is not None:
                remaining = deadline - time.time()
                if remaining <= 0:
                    return
                s.settimeout(remaining)
            ev = _recv(f)
            if ev is None:                       # daemon stopped / closed
                return
            yield ev
    except (OSError, socket.timeout):
        return
    finally:
        with contextlib.suppress(Exception):
            f.close()
            s.close()


# --------------------------------------------------------------------------
# resident hooks — scripts injected before any page script on every target.
# One registry + browser-level attach thread PER (host, port): each keeps its own
# CDP connection and applies its hooks to every current and future page/webview
# session of that instance. When the browser goes away the hooks stay registered
# and the thread polls (about once a second) to attach again on the same port.
#
# Two CDP realities shape the design (both verified against Chrome):
#   * Browser-level auto-attach does NOT attach to tabs that already exist — we
#     attach to those explicitly, register the script, and DON'T reload them
#     (never yank a page out from under the user; their next navigation is hooked).
#   * A tab created with a URL (`open URL`) commits its first document before we
#     can register, so that first load misses the script. We detect it (the tab is
#     new and already at a real URL when we attach) and reload once — the reload's
#     document carries the hook. A tab created blank then navigated needs no reload.
#
# The attach thread is the SOLE owner of its CDP connection (conn.call there
# competes with nothing), so dispatch-thread entry points only mutate the shared
# entry registry + a pending-removal list and let the thread reconcile.
# --------------------------------------------------------------------------
_HOOK_INSTANCES = {}                 # (host, port) -> _HookInstance
_HOOK_REG_LOCK = threading.RLock()
_HOOK_SEQ_LOCK = threading.Lock()
_HOOK_SEQ = 0


class _HookInstance:
    def __init__(self, host, port):
        self.host, self.port = host, port
        self.label = f"{host}:{port}"
        self.lock = threading.RLock()          # registry + session data
        self.attach_lock = threading.Lock()    # one creator at a time
        self.hooks = collections.OrderedDict()
        self.pending_remove = []
        self.ident = {}                        # id -> {sessionId: identifier}
        self.sessions = {}                     # sessionId -> targetId
        self.preexisting = set()
        self.reloaded = set()
        self.conn = None
        self.thread = None
        self.stop = None
        self.attached = False


def _hook_key(host, port):
    return _host_port(host, port)


def _hook_label(host, port):
    h, p = _host_port(host, port)
    return f"{h}:{p}"


def _hook_instance(host, port):
    key = _hook_key(host, port)
    with _HOOK_REG_LOCK:
        inst = _HOOK_INSTANCES.get(key)
        if inst is None:
            inst = _HookInstance(key[0], key[1])
            _HOOK_INSTANCES[key] = inst
        return inst


def _hook_get(host, port):
    with _HOOK_REG_LOCK:
        return _HOOK_INSTANCES.get(_hook_key(host, port))


def _hook_new_id():
    global _HOOK_SEQ
    with _HOOK_SEQ_LOCK:
        _HOOK_SEQ += 1
        return f"h{_HOOK_SEQ}"


def _hook_drain(conn, timeout):
    """Next CDP message, buffered-events-first so conn.call()'s leftovers are seen."""
    if conn.buf:
        return conn.buf.pop(0)
    try:
        return conn.q.get(timeout=timeout)
    except queue.Empty:
        return None


def _hook_clear_live(inst, conn=None):
    with inst.lock:
        if conn is not None and inst.conn is not conn:
            return
        inst.attached = False
        inst.conn = None
        inst.sessions.clear()
        inst.ident.clear()
        inst.preexisting.clear()
        inst.reloaded.clear()


def _hook_drain_offline(inst):
    """Removals need no CDP calls while disconnected: drop them from the registry."""
    with inst.lock:
        for hid in list(inst.pending_remove):
            inst.hooks.pop(hid, None)
            inst.ident.pop(hid, None)
            with contextlib.suppress(ValueError):
                inst.pending_remove.remove(hid)


def _hook_reconcile(inst, conn):
    """Register any (hook, session) pair not yet applied and process removals.

    Attach-thread only, so conn has a single owner here."""
    with inst.lock:
        hooks = list(inst.hooks.items())
        removing = list(inst.pending_remove)
        sessions = list(inst.sessions)
        ident_seen = {hid: set(seen) for hid, seen in inst.ident.items()}
    removing_set = set(removing)
    for hid, source in hooks:
        if hid in removing_set:
            continue
        seen = ident_seen.get(hid, set())
        for sid in sessions:
            if sid in seen:
                continue
            try:
                r = conn.call("Page.addScriptToEvaluateOnNewDocument",
                              {"source": source}, session_id=sid)
            except Exception:
                continue
            ident = r.get("identifier")
            with inst.lock:
                if hid in inst.hooks:
                    inst.ident.setdefault(hid, {})[sid] = ident
    if removing:
        for hid in removing:
            with inst.lock:
                idents = list(inst.ident.get(hid, {}).items())
            for sid, ident in idents:
                with contextlib.suppress(Exception):
                    conn.call("Page.removeScriptToEvaluateOnNewDocument",
                              {"identifier": ident}, session_id=sid)
            with inst.lock:
                inst.ident.pop(hid, None)
                inst.hooks.pop(hid, None)
                with contextlib.suppress(ValueError):
                    inst.pending_remove.remove(hid)


def _hook_missed_first_load(inst, target_id, session_id, url):
    """A brand-new tab already sitting at a real URL when we attached — its first
    document loaded before the script was registered, so reload once to apply it."""
    with inst.lock:
        if target_id in inst.preexisting or session_id in inst.reloaded:
            return False
    return bool(url) and url != "about:blank" and not url.startswith("chrome://")


def _hook_session_loop(inst, conn, stop):
    try:
        while not stop.is_set():
            if not getattr(conn.conn, "connected", True):
                return "error"
            _hook_reconcile(inst, conn)
            m = _hook_drain(conn, 0.1)
            if m is None:
                continue
            if "__error__" in m:
                return "error"
            method, p = m.get("method"), m.get("params", {})
            if method == "Target.attachedToTarget":
                sid, ti = p.get("sessionId"), p.get("targetInfo", {})
                tid, turl = ti.get("targetId"), ti.get("url", "")
                if ti.get("type") in ("page", "webview"):
                    with inst.lock:
                        inst.sessions[sid] = tid
                    with contextlib.suppress(Exception):
                        conn.call("Page.enable", session_id=sid)
                    _hook_reconcile(inst, conn)    # register before the page runs (blank tabs)
                    if _hook_missed_first_load(inst, tid, sid, turl):
                        with inst.lock:
                            inst.reloaded.add(sid)
                        with contextlib.suppress(Exception):
                            conn.call("Page.reload", session_id=sid)   # apply to the first load
                # resume the target whether or not we hook it (it may have paused on start)
                with contextlib.suppress(Exception):
                    conn.call("Runtime.runIfWaitingForDebugger", session_id=sid)
            elif method == "Target.detachedFromTarget":
                sid = p.get("sessionId")
                with inst.lock:
                    inst.sessions.pop(sid, None)
                    inst.reloaded.discard(sid)
                    for seen in inst.ident.values():
                        seen.pop(sid, None)
        return "stop"
    except Exception:
        return "error"


def _hook_connect(inst):
    import chromectl.cli as cli
    conn = cli.CDP(cli.browser_ws(inst.host, inst.port))
    try:
        # Snapshot the tabs open right now: auto-attach won't report them, and we must
        # NOT reload them (they're the user's, mid-task). Then enable auto-attach for
        # every FUTURE tab and explicitly attach to each pre-existing one. All of this
        # is synchronous so a tab opened right after hook_add is already covered; stray
        # attachedToTarget events buffer on conn and the loop drains them once it owns it.
        pre = set()
        with contextlib.suppress(Exception):
            for t in cli.list_targets(inst.host, inst.port):
                if t.get("type") in ("page", "webview"):
                    pre.add(t["id"])
        with inst.lock:
            inst.preexisting = set(pre)
            inst.reloaded.clear()
        conn.call("Target.setAutoAttach",
                  {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True})
        for tid in pre:
            with contextlib.suppress(Exception):
                conn.call("Target.attachToTarget", {"targetId": tid, "flatten": True})
    except BaseException:
        with contextlib.suppress(Exception):
            conn.close()
        raise
    return conn


def _hook_manager_loop(inst, first_conn, stop):
    conn = first_conn
    owner = first_conn
    try:
        while not stop.is_set():
            with inst.lock:
                has_hooks = bool(inst.hooks)
            if not has_hooks:
                break
            if conn is None:
                try:
                    conn = _hook_connect(inst)
                except Exception:
                    conn = None
                    _hook_drain_offline(inst)
                    with inst.lock:
                        if not inst.hooks:
                            break
                    if stop.wait(1.0):
                        break
                    continue
                owner = conn
                with inst.lock:
                    inst.conn = conn
                    inst.attached = True
            reason = _hook_session_loop(inst, conn, stop)
            if reason == "stop":
                with contextlib.suppress(Exception):
                    conn.call("Target.setAutoAttach",
                              {"autoAttach": False, "waitForDebuggerOnStart": False,
                               "flatten": True}, timeout=2)
            with contextlib.suppress(Exception):
                conn.close()
            conn = None
            _hook_clear_live(inst, owner)
            _hook_drain_offline(inst)
            if stop.is_set():
                break
            with inst.lock:
                if not inst.hooks:
                    break
            if stop.wait(1.0):
                break
    finally:
        with contextlib.suppress(Exception):
            if conn is not None:
                conn.call("Target.setAutoAttach",
                          {"autoAttach": False, "waitForDebuggerOnStart": False,
                           "flatten": True}, timeout=2)
                conn.close()
        _hook_clear_live(inst, owner)
        _hook_drain_offline(inst)
        with inst.lock:
            if inst.thread is threading.current_thread():
                inst.thread = None
                inst.stop = None


def _hook_ensure_attached(inst):
    with inst.attach_lock:
        with inst.lock:
            th, stop = inst.thread, inst.stop
        if th is not None and th.is_alive() and (stop is None or not stop.is_set()):
            return
        if th is not None and th.is_alive():
            th.join(timeout=2.0)
        conn = _hook_connect(inst)
        stop_ev = threading.Event()
        th = threading.Thread(target=_hook_manager_loop, args=(inst, conn, stop_ev),
                              daemon=True, name=f"hooks-{inst.host}-{inst.port}")
        with inst.lock:
            inst.conn = conn
            inst.stop = stop_ev
            inst.attached = True
            inst.thread = th
        th.start()


def _hook_maybe_detach(inst):
    """Tear the auto-attach connection down once nothing is registered."""
    with inst.lock:
        if inst.hooks:
            return
        stop = inst.stop
    if stop is not None and not stop.is_set():
        stop.set()                          # the attach thread closes conn on exit


def _hook_wait(pred, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline and not pred():
        time.sleep(0.05)


def _hook_ready(inst, hid):
    with inst.lock:
        return (len(inst.sessions) >= len(inst.preexisting)
                and len(inst.ident.get(hid, {})) >= len(inst.sessions))


def _hook_applied(inst, hid):
    with inst.lock:
        return len(inst.ident.get(hid, {}))


def _hook_attached(inst):
    with inst.lock:
        return inst.attached


def _hook_hook_absent(inst, hid):
    with inst.lock:
        return hid not in inst.hooks


def _hook_has_hooks(inst):
    with inst.lock:
        return bool(inst.hooks)


def hook_add(host, port, source, hook_id=None):
    """Register a hook and (re)apply it to every current and future target."""
    import chromectl.cli as cli
    if not _IN_DAEMON:
        raise cli.UserError("resident hooks need the daemon "
                            "(chromectl daemon start; then --daemon)", "bad-args")
    inst = _hook_instance(host, port)
    hid = hook_id or _hook_new_id()
    with inst.lock:
        inst.hooks[hid] = source
        with contextlib.suppress(ValueError):
            inst.pending_remove.remove(hid)
    try:
        _hook_ensure_attached(inst)
    except BaseException:
        with inst.lock:
            if inst.hooks.get(hid) == source:
                inst.hooks.pop(hid, None)
        raise
    # let the attach thread apply to the tabs open right now, for an honest count
    _hook_wait(lambda: _hook_ready(inst, hid))
    return {"id": hid, "sessions": _hook_applied(inst, hid),
            "instance": inst.label, "attached": _hook_attached(inst)}


def hook_remove(host, port, hook_id):
    inst = _hook_get(host, port)
    label = _hook_label(host, port)
    if inst is None:
        return {"removed": False, "id": hook_id, "instance": label}
    with inst.lock:
        exists = hook_id in inst.hooks
        if exists and hook_id not in inst.pending_remove:
            inst.pending_remove.append(hook_id)
        need_live = inst.attached and inst.conn is not None
        if exists and not need_live:
            inst.hooks.pop(hook_id, None)
            inst.ident.pop(hook_id, None)
            with contextlib.suppress(ValueError):
                inst.pending_remove.remove(hook_id)
    if not exists:
        return {"removed": False, "id": hook_id, "instance": label}
    if need_live:
        _hook_wait(lambda: _hook_hook_absent(inst, hook_id))
        _hook_drain_offline(inst)
        with inst.lock:
            inst.hooks.pop(hook_id, None)
            inst.ident.pop(hook_id, None)
            with contextlib.suppress(ValueError):
                inst.pending_remove.remove(hook_id)
    _hook_maybe_detach(inst)
    return {"removed": True, "id": hook_id, "instance": label}


def hook_clear(host, port):
    inst = _hook_get(host, port)
    label = _hook_label(host, port)
    if inst is None:
        return {"removed": 0, "instance": label}
    with inst.lock:
        ids = list(inst.hooks)
        for hid in ids:
            if hid not in inst.pending_remove:
                inst.pending_remove.append(hid)
        need_live = inst.attached and inst.conn is not None
        if not need_live:
            for hid in ids:
                inst.hooks.pop(hid, None)
                inst.ident.pop(hid, None)
            inst.pending_remove.clear()
    if ids:
        if need_live:
            _hook_wait(lambda: not _hook_has_hooks(inst))
            _hook_drain_offline(inst)
            with inst.lock:
                for hid in ids:
                    inst.hooks.pop(hid, None)
                    inst.ident.pop(hid, None)
                    with contextlib.suppress(ValueError):
                        inst.pending_remove.remove(hid)
        _hook_maybe_detach(inst)
    return {"removed": len(ids), "instance": label}


def hook_list(host, port):
    inst = _hook_get(host, port)
    label = _hook_label(host, port)
    if inst is None:
        return {"running": False, "attached": False, "instance": label,
                "targets": 0, "hooks": []}
    with inst.lock:
        attached = inst.attached
        targets = len(inst.sessions)
        items = list(inst.hooks.items())
        hooks = [{"id": hid, "source": src,
                  "sessions": len(inst.ident.get(hid, {})),
                  "instance": label, "attached": attached}
                 for hid, src in items]
    return {"running": attached, "attached": attached, "instance": label,
            "targets": targets, "hooks": hooks}


def _hook_status():
    with _HOOK_REG_LOCK:
        insts = list(_HOOK_INSTANCES.values())
    total = 0
    for inst in insts:
        with inst.lock:
            total += len(inst.hooks)
    return total


def hook_shutdown():
    with _HOOK_REG_LOCK:
        insts = list(_HOOK_INSTANCES.values())
        _HOOK_INSTANCES.clear()
    for inst in insts:
        with inst.lock:
            stop = inst.stop
            inst.hooks.clear()
            inst.pending_remove.clear()
        if stop is not None:
            stop.set()


# --------------------------------------------------------------------------
# server side
# --------------------------------------------------------------------------
_PARSER = None
_PARSE_LOCK = threading.RLock()


def _parser(cli):
    """Build the argparse tree once and reuse it. Rebuilding it per request cost
    ~11ms — the dominant per-call expense — and argparse parsers are safe to
    parse_args() repeatedly (each call returns a fresh Namespace)."""
    global _PARSER
    with _PARSE_LOCK:
        if _PARSER is None:
            _PARSER = cli.build_parser()
        return _PARSER


def _is_passthrough(args):
    """A command the daemon must NOT run in-process: it streams/blocks or manages
    OS processes, or it's the client-side `buffer subscribe`. The client (cx) runs
    these locally instead. The daemon is the single source of truth for this, so a
    thin client needs no copy of the list."""
    return (args.cmd in NON_ROUTABLE
            or (args.cmd == "buffer" and getattr(args, "action", None) == "subscribe"))


# Options and positionals that name a file or directory.
_PATH_ARGS = ("out", "file", "files", "shot", "har", "burp", "curl", "body_file", "as_", "vs", "dir",
              "from_")


def _reads_stdin(args):
    return any(getattr(args, name, None) == "-" for name in _PATH_ARGS)


def _use_cwd(args, cwd):
    """Relative paths mean the caller's directory, not the one the daemon was started in."""
    if not cwd:
        return
    args.cwd = cwd                       # for default output names
    for name in _PATH_ARGS:
        v = getattr(args, name, None)
        if isinstance(v, str) and v:
            setattr(args, name, os.path.join(cwd, os.path.expanduser(v)))
        elif isinstance(v, list):
            setattr(args, name, [os.path.join(cwd, os.path.expanduser(x)) for x in v])


def _run_command(cli, argv, cwd=None):
    """Parse+dispatch one argv inside the daemon, capturing output and code.

    Reuses cli.dispatch (same -i resolution and error mapping as the CLI). The
    serving process installs thread-aware proxies on sys.stdout/sys.stderr; this
    command thread's buffers catch its output (including rich) without touching
    another command's. Returns a response dict; a non-routable command yields
    {"passthrough": true} so the client runs it locally instead.
    """
    out, errbuf = io.StringIO(), io.StringIO()
    _OUT_TLS.stdout = out
    _OUT_TLS.stderr = errbuf
    try:
        try:
            with _PARSE_LOCK:
                args = cli.parse_argv(argv, _parser(cli))
        except SystemExit as e:             # argparse rejected the args
            code = e.code if isinstance(e.code, int) else (0 if e.code is None else 2)
            return {"ok": code == 0, "code": code,
                    "stdout": out.getvalue(), "stderr": errbuf.getvalue()}
        if _is_passthrough(args) or _reads_stdin(args):
            return {"ok": True, "passthrough": True}
        _use_cwd(args, cwd)
        code = 0
        try:
            cli.dispatch(args)
        except SystemExit as e:             # die() exits this way
            code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        except BaseException as e:          # never let one bad request kill the loop
            code = 1
            errbuf.write(f"{type(e).__name__}: {e}\n")
        return {"ok": code == 0, "code": code,
                "stdout": out.getvalue(), "stderr": errbuf.getvalue()}
    finally:
        for name in ("stdout", "stderr"):
            with contextlib.suppress(AttributeError):
                delattr(_OUT_TLS, name)
        cli._release_pool_locks()


_STOP = threading.Event()
_SRV = None                     # the listening socket, so shutdown can unblock accept()


def _process(req, cli, started):
    """Turn one request into one response dict. A 'shutdown' response also
    carries {"shutdown": true} so the caller knows to stop the server."""
    op = req.get("op")
    if op == "ping":
        return {"ok": True}
    if op == "status":
        with cli._POOL_LOCK:
            pooled = len(cli._RUN_POOL)
        from chromectl import __version__
        return {"ok": True, "pid": os.getpid(), "version": __version__,
                "uptime": round(time.time() - started, 1),
                "pooled": pooled, "capturing": _has_running_capture(),
                "subscribers": len(_SUBSCRIBERS), "hooks": _hook_status()}
    if op == "shutdown":
        return {"ok": True, "shutdown": True}
    argv = req.get("argv")
    if argv is None:
        return {"ok": False, "code": 2, "stdout": "", "stderr": "bad request: no argv\n"}
    result = _run_command(cli, argv, req.get("cwd"))
    if not result.get("passthrough"):
        _evict_dead(cli)
    return result


def _serve_subscribe(f, req):
    """Stream capture events to one subscriber until it disconnects or we stop.

    Runs in its own connection thread and holds no dispatch lock, so commands
    (and other subscribers) keep flowing while it streams."""
    q = queue.Queue(maxsize=1000)
    with _SUB_LOCK:
        _SUBSCRIBERS.add(q)
    try:
        cap = _select_capture()
        _send(f, {"event": "subscribed", "capturing": _has_running_capture(),
                  "target": cap.target if cap else None})
        backlog = int(req.get("backlog") or 0)
        if backlog:
            if isinstance(_BUFFER, collections.deque):
                with _BUFFER_LOCK:
                    recent = list(_BUFFER)[-backlog:]
            elif cap is not None:
                with cap.lock:
                    recent = list(cap.ring)[-backlog:]
            else:
                recent = []
            for tx in recent:
                _send(f, {"event": "request", "tx": tx})
        while not _STOP.is_set():
            try:
                tx = q.get(timeout=0.5)
            except queue.Empty:
                continue                     # loop so _STOP is noticed promptly
            _send(f, {"event": "request", "tx": tx})
    except OSError:
        pass                                 # subscriber hung up
    finally:
        with _SUB_LOCK:
            _SUBSCRIBERS.discard(q)
        with contextlib.suppress(Exception):
            f.close()


def _handle(conn, cli, started):
    """Serve one connection (in its own thread) until the client disconnects.

    A `subscribe` op turns the connection into a one-way event stream; every
    other request is the usual request/response, and many can share one
    connection (the persistent Client)."""
    conn.settimeout(None)
    f = conn.makefile("rwb")
    try:
        while True:
            req = _recv(f)
            if req is None:                  # client hung up
                return
            if req.get("op") == "subscribe":
                _serve_subscribe(f, req)     # streams until disconnect
                return
            resp = _process(req, cli, started)
            _send(f, resp)
            if resp.get("shutdown"):
                _STOP.set()
                with contextlib.suppress(Exception):
                    _SRV.close()             # unblock the accept loop
                return
    except OSError:
        pass                                 # a client that hung up mid-request
    finally:
        with contextlib.suppress(Exception):
            f.close()


def _evict_dead(cli):
    """Drop pooled connections whose reader thread has died, so the next call
    for that target reconnects instead of raising on a corpse."""
    with cli._POOL_LOCK:
        for ws, c in list(cli._RUN_POOL.items()):
            if not getattr(c, "_alive", False):
                cli._RUN_POOL.pop(ws, None)


def serve():
    """Run the accept loop until a shutdown op. Blocks. One thread per
    connection: commands run concurrently, serialized per tab by the pooled
    connection's lock; subscribe streams run alongside them."""
    global _IN_DAEMON, _SRV
    import chromectl.cli as cli
    os.makedirs(_DIR, exist_ok=True)
    if is_running():
        raise cli.UserError("daemon already running", "exists")
    if os.path.exists(SOCK):                # stale socket from a crash
        os.unlink(SOCK)
    _STOP.clear()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(SOCK)
    os.chmod(SOCK, 0o600)                   # user-only; no network exposure
    srv.listen(16)
    _SRV = srv
    with open(PIDFILE, "w") as f:
        f.write(str(os.getpid()))
    real_out, real_err = sys.stdout, sys.stderr
    out_proxy = _StreamProxy(real_out, "stdout")
    err_proxy = _StreamProxy(real_err, "stderr")
    sys.stdout, sys.stderr = out_proxy, err_proxy
    cli._RUN_ACTIVE = True                  # make connect() pool into cli._RUN_POOL
    _IN_DAEMON = True
    started = time.time()
    try:
        while not _STOP.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                break                       # socket closed by shutdown
            threading.Thread(target=_handle, args=(conn, cli, started),
                             daemon=True).start()
    finally:
        _STOP.set()
        _IN_DAEMON = False
        with contextlib.suppress(Exception):
            buffer_stop()
        with contextlib.suppress(Exception):
            hook_shutdown()
        with _SUB_LOCK:
            _SUBSCRIBERS.clear()
        cli._RUN_ACTIVE = False         # don't leak pooling into anything else
        with contextlib.suppress(Exception):
            srv.close()
        _SRV = None
        with cli._POOL_LOCK:
            conns = list(cli._RUN_POOL.values())
            cli._RUN_POOL.clear()
            cli._POOL_PENDING.clear()
        for c in conns:
            c._pooled = False
            with contextlib.suppress(Exception):
                c.close()
        if sys.stdout is out_proxy:
            sys.stdout = real_out
        if sys.stderr is err_proxy:
            sys.stderr = real_err
        # Only remove the socket/pidfile if they're still ours: on a rapid
        # stop→start, a newer daemon may already own them, and a blind unlink
        # here would delete the live one's files out from under it.
        mine = False
        with contextlib.suppress(OSError, ValueError):
            mine = open(PIDFILE).read().strip() == str(os.getpid())
        if mine:
            for path in (SOCK, PIDFILE):
                with contextlib.suppress(OSError):
                    os.unlink(path)
