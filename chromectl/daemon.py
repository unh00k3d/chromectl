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
    {"op": "status"}                    -> {"ok": true, "pid", "uptime", "pooled", ...}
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

# Commands that stream/block (run until Ctrl-C or --max) or manage OS processes:
# these must run in their own process, never inside the shared daemon loop.
NON_ROUTABLE = {
    "watch", "console", "logs", "intercept", "capture", "dialog", "repl",
    "run", "start", "stop", "daemon", "heapsnapshot", "heap", "download",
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

    def __init__(self, timeout=30):
        if not is_running():
            raise ConnectionError("no daemon running (start it: chromectl daemon start)")
        self._s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._s.settimeout(timeout)
        self._s.connect(SOCK)
        self._f = self._s.makefile("rwb")

    def call(self, argv):
        """Run one command; return {ok, code, stdout, stderr}."""
        _send(self._f, {"argv": list(argv)})
        return _recv(self._f) or {}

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
    """Forward one argv to the daemon; print its output; return its exit code."""
    with _dial() as f:
        _send(f, {"argv": list(argv)})
        resp = _recv(f) or {}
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
# The daemon holds one CDP connection with Network enabled and a background
# thread appending each request to a bounded deque, so an agent can watch traffic
# accumulate and `replay --last` any of it without pre-arming a capture. Records
# hold the full request (method/url/headers/postData) — enough to replay — but
# not response bodies, so memory stays bounded by maxlen.
# --------------------------------------------------------------------------
_BUFFER = collections.deque(maxlen=1000)
_BUFFER_LOCK = threading.Lock()
_CAPTURE = None                 # {cdp, thread, stop, target, started} while running
_SUBSCRIBERS = set()            # live subscriber queues, fed by the capture loop
_SUB_LOCK = threading.Lock()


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


def buffer_start(host, port, target, maxlen=1000):
    global _CAPTURE, _BUFFER
    import chromectl.cli as cli
    if not _IN_DAEMON:
        raise cli.UserError("the capture buffer needs the daemon "
                            "(chromectl daemon start; then --daemon)", "bad-args")
    if _CAPTURE:
        raise cli.UserError("a capture buffer is already running (buffer stop first)", "exists")
    t = cli.resolve(host, port, target)
    conn = cli.CDP(cli._target_ws(t))
    conn.target_id = t.get("id")
    conn.start_network(wait=True)               # also attaches cross-origin frames/workers
    _BUFFER = collections.deque(maxlen=maxlen)
    stop = threading.Event()
    th = threading.Thread(target=_capture_loop, args=(conn, stop, t.get("id")), daemon=True)
    _CAPTURE = {"cdp": conn, "thread": th, "stop": stop,
                "target": t.get("url", ""), "started": time.time()}
    th.start()
    return {"target": t.get("url", ""), "id": t.get("id"), "maxlen": maxlen}


def buffer_stop():
    global _CAPTURE
    if not _CAPTURE:
        return {"stopped": False}
    _CAPTURE["stop"].set()
    with contextlib.suppress(Exception):
        _CAPTURE["cdp"].call("Network.disable", timeout=5)
    with contextlib.suppress(Exception):
        _CAPTURE["cdp"].close()
    target = _CAPTURE["target"]
    _CAPTURE = None
    return {"stopped": True, "target": target}


def buffer_list(maxn=50):
    with _BUFFER_LOCK:
        items = list(_BUFFER)
    running = bool(_CAPTURE)
    return {"running": running, "target": _CAPTURE["target"] if running else None,
            "count": len(items),
            "transactions": [{"i": i, "method": x["method"], "url": x["url"],
                              "status": x["status"], "type": x["type"]}
                             for i, x in enumerate(items)][-maxn:]}


def buffer_get(index):
    """Return the full record at index (negative counts from the end)."""
    with _BUFFER_LOCK:
        items = list(_BUFFER)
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
# Mirrors the capture buffer: one BROWSER-level CDP connection with auto-attach,
# and a background thread that keeps the registered hooks applied to every current
# and future page/webview session. This survives navigations and new tabs, which a
# per-connection `hook` in the CLI cannot. See cli.STEALTH_JS.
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
# registry + a pending-removal list under _HOOK_LOCK and let the thread reconcile.
# --------------------------------------------------------------------------
_HOOKS = collections.OrderedDict()   # id -> source           (dispatch thread writes, locked)
_HOOK_REMOVE = []                    # ids pending removal     (dispatch thread appends, locked)
_HOOK_LOCK = threading.Lock()
_HOOK_ATTACH = None                  # {cdp, thread, stop} while active
_HOOK_IDENT = {}                     # id -> {sessionId: script identifier}  (attach thread owns)
_HOOK_SESSIONS = {}                  # sessionId -> targetId                 (attach thread owns)
_HOOK_PREEXISTING = set()            # targetIds present when we attached (never reload these)
_HOOK_RELOADED = set()               # sessionIds already reloaded once (avoid loops)
_HOOK_SEQ = 0


def _hook_new_id():
    global _HOOK_SEQ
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


def _hook_reconcile(conn):
    """Register any (hook, session) pair not yet applied and process removals.

    Attach-thread only, so conn has a single owner here."""
    with _HOOK_LOCK:
        hooks = list(_HOOKS.items())
        removing = list(_HOOK_REMOVE)
    for hid, source in hooks:
        seen = _HOOK_IDENT.setdefault(hid, {})
        for sid in list(_HOOK_SESSIONS):
            if sid in seen:
                continue
            try:
                r = conn.call("Page.addScriptToEvaluateOnNewDocument",
                              {"source": source}, session_id=sid)
                seen[sid] = r.get("identifier")
            except Exception:
                pass
    if removing:
        for hid in removing:
            for sid, ident in list(_HOOK_IDENT.get(hid, {}).items()):
                with contextlib.suppress(Exception):
                    conn.call("Page.removeScriptToEvaluateOnNewDocument",
                              {"identifier": ident}, session_id=sid)
            _HOOK_IDENT.pop(hid, None)
        with _HOOK_LOCK:
            for hid in removing:
                _HOOKS.pop(hid, None)
                if hid in _HOOK_REMOVE:
                    _HOOK_REMOVE.remove(hid)


def _hook_missed_first_load(target_id, session_id, url):
    """A brand-new tab already sitting at a real URL when we attached — its first
    document loaded before the script was registered, so reload once to apply it."""
    if target_id in _HOOK_PREEXISTING or session_id in _HOOK_RELOADED:
        return False
    return bool(url) and url != "about:blank" and not url.startswith("chrome://")


def _hook_attach_loop(conn, stop):
    try:
        while not stop.is_set():
            _hook_reconcile(conn)
            m = _hook_drain(conn, 0.1)
            if m is None:
                continue
            if "__error__" in m:
                break
            method, p = m.get("method"), m.get("params", {})
            if method == "Target.attachedToTarget":
                sid, ti = p.get("sessionId"), p.get("targetInfo", {})
                tid, turl = ti.get("targetId"), ti.get("url", "")
                if ti.get("type") in ("page", "webview"):
                    _HOOK_SESSIONS[sid] = tid
                    with contextlib.suppress(Exception):
                        conn.call("Page.enable", session_id=sid)
                    _hook_reconcile(conn)          # register before the page runs (blank tabs)
                    if _hook_missed_first_load(tid, sid, turl):
                        _HOOK_RELOADED.add(sid)
                        with contextlib.suppress(Exception):
                            conn.call("Page.reload", session_id=sid)   # apply to the first load
                # resume the target whether or not we hook it (it may have paused on start)
                with contextlib.suppress(Exception):
                    conn.call("Runtime.runIfWaitingForDebugger", session_id=sid)
            elif method == "Target.detachedFromTarget":
                sid = p.get("sessionId")
                _HOOK_SESSIONS.pop(sid, None)
                _HOOK_RELOADED.discard(sid)
                for seen in _HOOK_IDENT.values():
                    seen.pop(sid, None)
    finally:
        with contextlib.suppress(Exception):
            conn.call("Target.setAutoAttach",
                      {"autoAttach": False, "waitForDebuggerOnStart": False, "flatten": True},
                      timeout=5)
        with contextlib.suppress(Exception):
            conn.close()
        _HOOK_SESSIONS.clear()
        _HOOK_IDENT.clear()
        _HOOK_PREEXISTING.clear()
        _HOOK_RELOADED.clear()


def _hook_ensure_attached(host, port):
    global _HOOK_ATTACH
    if _HOOK_ATTACH:
        return
    import chromectl.cli as cli
    conn = cli.CDP(cli.browser_ws(host, port))
    # Snapshot the tabs open right now: auto-attach won't report them, and we must
    # NOT reload them (they're the user's, mid-task). Then enable auto-attach for
    # every FUTURE tab and explicitly attach to each pre-existing one. All of this
    # is synchronous so a tab opened right after hook_add is already covered; stray
    # attachedToTarget events buffer on conn and the loop drains them once it owns it.
    _HOOK_PREEXISTING.clear()
    _HOOK_RELOADED.clear()
    with contextlib.suppress(Exception):
        for t in cli.list_targets(host, port):
            if t.get("type") in ("page", "webview"):
                _HOOK_PREEXISTING.add(t["id"])
    conn.call("Target.setAutoAttach",
              {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True})
    for tid in list(_HOOK_PREEXISTING):
        with contextlib.suppress(Exception):
            conn.call("Target.attachToTarget", {"targetId": tid, "flatten": True})
    stop = threading.Event()
    th = threading.Thread(target=_hook_attach_loop, args=(conn, stop), daemon=True)
    _HOOK_ATTACH = {"cdp": conn, "thread": th, "stop": stop}
    th.start()


def _hook_maybe_detach():
    """Tear the auto-attach connection down once nothing is registered."""
    global _HOOK_ATTACH
    with _HOOK_LOCK:
        empty = not _HOOKS
    if empty and _HOOK_ATTACH:
        _HOOK_ATTACH["stop"].set()          # the attach thread closes conn on exit
        _HOOK_ATTACH = None


def _hook_wait(pred, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline and not pred():
        time.sleep(0.05)


def hook_add(host, port, source, hook_id=None):
    """Register a hook and (re)apply it to every current and future target."""
    import chromectl.cli as cli
    if not _IN_DAEMON:
        raise cli.UserError("resident hooks need the daemon "
                            "(chromectl daemon start; then --daemon)", "bad-args")
    hid = hook_id or _hook_new_id()
    with _HOOK_LOCK:
        _HOOKS[hid] = source
    _hook_ensure_attached(host, port)
    # let the attach thread apply to the tabs open right now, for an honest count
    _hook_wait(lambda: len(_HOOK_IDENT.get(hid, {})) >= len(_HOOK_SESSIONS))
    return {"id": hid, "sessions": len(_HOOK_IDENT.get(hid, {}))}


def hook_remove(hook_id):
    with _HOOK_LOCK:
        exists = hook_id in _HOOKS
        if exists and hook_id not in _HOOK_REMOVE:
            _HOOK_REMOVE.append(hook_id)
    if not exists:
        return {"removed": False, "id": hook_id}
    _hook_wait(lambda: hook_id not in _HOOKS)
    _hook_maybe_detach()
    return {"removed": True, "id": hook_id}


def hook_clear():
    with _HOOK_LOCK:
        ids = list(_HOOKS)
        for hid in ids:
            if hid not in _HOOK_REMOVE:
                _HOOK_REMOVE.append(hid)
    if ids:
        _hook_wait(lambda: not _HOOKS)
    _hook_maybe_detach()
    return {"removed": len(ids)}


def hook_list():
    with _HOOK_LOCK:
        items = list(_HOOKS.items())
    hooks = [{"id": hid, "source": src, "sessions": len(_HOOK_IDENT.get(hid, {}))}
             for hid, src in items]
    return {"running": bool(_HOOK_ATTACH), "targets": len(_HOOK_SESSIONS), "hooks": hooks}


def hook_shutdown():
    global _HOOK_ATTACH
    if _HOOK_ATTACH:
        _HOOK_ATTACH["stop"].set()
        _HOOK_ATTACH = None
    with _HOOK_LOCK:
        _HOOKS.clear()
        _HOOK_REMOVE.clear()


# --------------------------------------------------------------------------
# server side
# --------------------------------------------------------------------------
_PARSER = None


def _parser(cli):
    """Build the argparse tree once and reuse it. Rebuilding it per request cost
    ~11ms — the dominant per-call expense — and argparse parsers are safe to
    parse_args() repeatedly (each call returns a fresh Namespace)."""
    global _PARSER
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


def _run_command(cli, argv):
    """Parse+dispatch one argv inside the daemon, capturing output and code.

    Reuses cli.dispatch (same -i resolution and error mapping as the CLI). The
    lazy consoles are reset so any human-mode rich output lands in our captured
    buffers rather than the daemon's own stdout. Returns a response dict; a
    non-routable command yields {"passthrough": true} so the client runs it
    locally instead.
    """
    out, errbuf = io.StringIO(), io.StringIO()
    cli.console._real = None
    cli.err._real = None
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(errbuf):
        try:
            args = cli.parse_argv(argv, _parser(cli))
        except SystemExit as e:             # argparse rejected the args
            code = e.code if isinstance(e.code, int) else (0 if e.code is None else 2)
            return {"ok": code == 0, "code": code,
                    "stdout": out.getvalue(), "stderr": errbuf.getvalue()}
        if _is_passthrough(args):
            return {"ok": True, "passthrough": True}
        try:
            cli.dispatch(args)
        except SystemExit as e:             # die() exits this way
            code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        except BaseException as e:          # never let one bad request kill the loop
            code = 1
            errbuf.write(f"{type(e).__name__}: {e}\n")
    return {"ok": code == 0, "code": code,
            "stdout": out.getvalue(), "stderr": errbuf.getvalue()}


# Commands run one at a time under this lock (the connection pool and the
# per-request stdout redirect are process-global); subscribe streams run outside
# it, concurrently, so a live subscriber never blocks command service.
_DISPATCH_LOCK = threading.Lock()
_STOP = threading.Event()
_SRV = None                     # the listening socket, so shutdown can unblock accept()


def _process(req, cli, started):
    """Turn one request into one response dict. A 'shutdown' response also
    carries {"shutdown": true} so the caller knows to stop the server."""
    op = req.get("op")
    if op == "ping":
        return {"ok": True}
    if op == "status":
        return {"ok": True, "pid": os.getpid(),
                "uptime": round(time.time() - started, 1),
                "pooled": len(cli._RUN_POOL), "capturing": bool(_CAPTURE),
                "subscribers": len(_SUBSCRIBERS), "hooks": len(_HOOKS)}
    if op == "shutdown":
        return {"ok": True, "shutdown": True}
    argv = req.get("argv")
    if argv is None:
        return {"ok": False, "code": 2, "stdout": "", "stderr": "bad request: no argv\n"}
    with _DISPATCH_LOCK:                     # serialize command execution
        result = _run_command(cli, argv)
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
        _send(f, {"event": "subscribed", "capturing": bool(_CAPTURE),
                  "target": _CAPTURE["target"] if _CAPTURE else None})
        backlog = int(req.get("backlog") or 0)
        if backlog:
            with _BUFFER_LOCK:
                recent = list(_BUFFER)[-backlog:]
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
    for ws, c in list(cli._RUN_POOL.items()):
        if not getattr(c, "_alive", False):
            cli._RUN_POOL.pop(ws, None)


def serve():
    """Run the accept loop until a shutdown op. Blocks. One thread per
    connection: commands are serialized by _DISPATCH_LOCK; subscribe streams run
    concurrently so they never block command service."""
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
        for c in list(cli._RUN_POOL.values()):
            c._pooled = False
            with contextlib.suppress(Exception):
                c.close()
        cli._RUN_POOL.clear()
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
