"""CDP connection and session-level event handling.

A connection owns one target (or a pooled one across `run`/daemon steps) and a background
reader thread that observes the events a session must never miss — JavaScript dialogs,
new tabs it opened, and main-frame navigation — before queueing anything for the command.
Everything that must not wait (answering a dialog, arming target discovery) is sent from
the reader or a timer with `send()`/`notify()`, never `call()`: a nested `call()` would
swallow the reply of whatever call the command itself is waiting on.
"""
import contextlib
import errno
import json
import queue
import socket
import threading
import time
from urllib.parse import urlsplit

import websocket

from . import netlog


class CDPError(RuntimeError):
    pass


class CDPTimeout(TimeoutError):
    """The browser took a command and never answered it.

    Its own class because a socket that cannot connect raises TimeoutError too, and
    that one means "nothing is there" while this one means "the page is stuck"."""


class _CmdLock:
    """Re-entrant lock for one pooled connection, tracking which thread holds it.

    The owner counts let the daemon release whatever a command thread still holds
    in a ``finally`` (even if the command failed before ``close()``) and let
    ``connect()`` spot a two-command lock cycle before blocking forever.
    """

    _held = threading.local()         # .locks: every lock the current thread holds

    def __init__(self):
        self._lock = threading.RLock()
        self._guard = threading.Lock()
        self._counts = {}
        self._owner = None

    def acquire(self, timeout=None):
        me = threading.get_ident()
        if timeout is None:
            ok = self._lock.acquire()
        else:
            ok = self._lock.acquire(timeout=max(0.0, timeout))
        if ok:
            with self._guard:
                self._counts[me] = self._counts.get(me, 0) + 1
                self._owner = me
            held = getattr(self._held, "locks", None)
            if held is None:
                held = self._held.locks = []
            held.append(self)
        return ok

    @classmethod
    def release_thread(cls):
        """Release whatever the current thread still holds, pooled or evicted since."""
        for lock in list(getattr(cls._held, "locks", ())):
            lock.release_one()

    def release_one(self):
        me = threading.get_ident()
        with self._guard:
            n = self._counts.get(me, 0)
            if n <= 0:
                return False
            if n == 1:
                del self._counts[me]
                if self._owner == me:
                    self._owner = None
            else:
                self._counts[me] = n - 1
        with contextlib.suppress(ValueError):
            self._held.locks.remove(self)
        self._lock.release()
        return True

    def owner(self):
        with self._guard:
            return self._owner

    def held(self):
        """How many times the current thread holds it."""
        with self._guard:
            return self._counts.get(threading.get_ident(), 0)


def events(c, deadline=None, poll=0.2, sessions=False):
    """Yield messages for `c`, buffered events first, then the live queue.

    Messages carrying a `sessionId` belong to an attached child session and are ignored
    here unless `sessions=True` (network capture wants every session). With `deadline`
    (a time.time() value) it stops at the deadline and yields None on an idle tick;
    buffered messages are drained even if the deadline has passed.
    """
    while True:
        if c.buf:
            m = c.buf.pop(0)
        else:
            if deadline is not None and time.time() >= deadline:
                return
            wait = poll if deadline is None else max(0.0, min(poll, deadline - time.time()))
            try:
                m = c.q.get(timeout=wait)
            except queue.Empty:
                if deadline is not None and time.time() >= deadline:
                    return
                yield None
                continue
        if isinstance(m, dict) and "__error__" in m:
            raise ConnectionError(m["__error__"])
        if isinstance(m, dict) and m.get("sessionId") and not sessions:
            continue
        yield m


def tcp_connect(host, port, timeout=10):
    """socket.create_connection, but never a socket that is connected to itself.

    `localhost` tries ::1 first, and Chrome listens on 127.0.0.1 only. When the port lies in
    the range the OS takes source ports from, it can pick the target port itself: TCP then
    connects the socket to itself, and we would read our own request as the answer. Such an
    address has no listener, so it counts as refused and the next one is tried.
    """
    err = None
    for family, kind, proto, _, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        s = None
        try:
            s = socket.socket(family, kind, proto)
            s.settimeout(timeout)
            s.connect(address)
            if s.getsockname() != s.getpeername():
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                return s
            err = ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
        except OSError as e:
            err = e
        if s is not None:
            s.close()
    raise err or OSError(f"no address for {host}")


def _ws_socket(ws_url, timeout):
    """The connected socket for a ws:// url; None (the library connects) for wss://."""
    u = urlsplit(ws_url)
    if u.scheme != "ws":
        return None
    s = tcp_connect(u.hostname, u.port or 80, timeout)
    for opt in websocket._socket.DEFAULT_SOCKET_OPTION:      # keepalive, as the library does
        s.setsockopt(*opt)
    return s


class CDP:
    DIALOG_GRACE = 0.3        # let a `dialog` command in another process answer first
    PAGE_READY_WAIT = 10      # a page may be busy that long while it loads; a wedged one never answers

    def __init__(self, ws_url, timeout=30):
        # suppress_origin: modern Chrome rejects DevTools WS connections that carry
        # a disallowed Origin header (a security fix against websites hitting the port).
        # Sending no Origin (like curl/node do) is accepted.
        self.conn = websocket.create_connection(
            ws_url, max_size=None, timeout=timeout, enable_multithread=True,
            suppress_origin=True, socket=_ws_socket(ws_url, timeout),
        )
        self.conn.settimeout(None)
        self._id = 0
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self.q = queue.Queue()
        self.buf = []          # stray events seen while waiting on a call()
        self._alive = True
        self.deadline = None   # when set, call() never waits past this time.time()
        self.target_id = None
        self.begun = time.time()      # when the current command started
        self._pooled = False
        self._idle = False
        self._cmd_lock = _CmdLock()
        self._untracked = set()       # request ids whose replies are dropped
        self._reply_hooks = {}        # request id -> callable(reply)
        self._cond = threading.Condition()
        self._dialogs = []            # completed dialog records since last report
        self._pending = None          # the dialog currently showing, if any
        self._opened = []             # tabs opened by this page since last report
        self._window_opens = []       # Page.windowOpen urls awaiting Target.targetCreated
        self._nav = False             # main-frame navigation since the last command
        self._dialog_policy = None    # None = delayed default; else "accept"/"dismiss"
        self._dialog_text = None
        self._page_enabled = False
        self._page_ready = threading.Event()
        self._discover_armed = False
        self.children = {}            # sessionId -> {type, targetId, url, parentSession}
        self.tracker = netlog.RequestTracker()
        self._net_enabled = False
        self._autoattach = False
        self._autoattach_ready = False
        self._child_cb = None
        self._last_attach = 0.0
        threading.Thread(target=self._reader, daemon=True).start()

    # ------------------------------------------------------------------ plumbing --
    def _reader(self):
        try:
            while self._alive:
                data = self.conn.recv()
                if not data:
                    if not getattr(self.conn, "connected", True):
                        raise ConnectionError("connection closed")
                    continue
                if isinstance(data, bytes):
                    data = data.decode("utf-8", "replace")
                m = json.loads(data)
                try:
                    self._observe(m)
                except Exception:
                    pass
                mid = m.get("id")
                if mid is not None:
                    with self._lock:
                        hook = self._reply_hooks.pop(mid, None)
                        dropped = mid in self._untracked
                        if dropped:
                            self._untracked.discard(mid)
                    if hook is not None:
                        try:
                            hook(m)
                        except Exception:
                            pass
                        continue
                    if dropped:
                        continue
                if not self._idle:
                    self.q.put(m)
        except Exception as e:
            if self._alive:
                self.q.put({"__error__": str(e)})

    def _command(self, method, params=None, session_id=None, on_reply=None, drop_reply=False):
        with self._lock:
            self._id += 1
            mid = self._id
            if on_reply is not None:
                self._reply_hooks[mid] = on_reply
            elif drop_reply:
                self._untracked.add(mid)
        msg = {"id": mid, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        with self._send_lock:
            self.conn.send(json.dumps(msg))
        return mid

    def send(self, method, params=None, session_id=None):
        """Fire a command without waiting; returns its id."""
        return self._command(method, params, session_id)

    def notify(self, method, params=None, session_id=None, on_reply=None):
        """Fire a command nobody waits on; its reply is dropped (or handed to `on_reply`)."""
        return self._command(method, params, session_id, on_reply=on_reply,
                             drop_reply=on_reply is None)

    def call(self, method, params=None, session_id=None, timeout=30):
        """Send a command and wait for its matching reply (never past `self.deadline`)."""
        mid = self.send(method, params, session_id)
        began = time.time()
        end = began + timeout
        if self.deadline is not None:
            end = min(end, self.deadline)
        while True:
            remain = end - time.time()
            if remain <= 0:
                break
            try:
                m = self.q.get(timeout=remain)
            except queue.Empty:
                break
            if "__error__" in m:
                raise ConnectionError(m["__error__"])
            if m.get("id") == mid:
                if "error" in m:
                    raise CDPError(m["error"].get("message", str(m["error"])))
                return m.get("result", {})
            self.buf.append(m)          # keep events for later consumers
        raise CDPTimeout(f"{method} timed out after {max(0, end - began):.3g}s — the page may be busy, or "
                         f"blocked by a JavaScript dialog (recover with `chromectl goto URL` "
                         f"or `chromectl reload`)")

    def next(self, timeout):
        """The next event, or None after `timeout` seconds.

        call() sets aside whatever arrives while it waits for its reply, so a loop that
        makes calls and reads only `q` never sees those events. Read through here."""
        if self.buf:
            return self.buf.pop(0)
        try:
            return self.q.get(timeout=timeout)
        except queue.Empty:
            return None

    def close(self):
        # Never leave a dialog showing on the tab.
        try:
            self._resolve_dialog()
        except Exception:
            pass
        if self._pooled:
            if self._cmd_lock.held() <= 1:     # a nested connect() leaves it in use
                self._idle = True
            self._cmd_lock.release_one()
            return
        self._alive = False
        try:
            self.conn.close()
        except Exception:
            pass

    # ----------------------------------------------------------- session events --
    def attach_page(self):
        """Observe Page events and emulate focus without waiting for either to answer.

        Page must stay enabled for the life of the connection, and on a tab wedged by a
        dialog Page.enable never returns; goto/reload rely on this being fire-and-forget.
        """
        self._page_enabled = True
        self.notify("Page.enable", on_reply=lambda _m: self._page_ready.set())
        self.notify("Emulation.setFocusEmulationEnabled", {"enabled": True})

        def armed(_m):
            with self._cond:
                self._discover_armed = True
                self._cond.notify_all()

        self.notify("Target.setDiscoverTargets", {"discover": True}, on_reply=armed)

    def wait_page_ready(self, timeout=None):
        """False when Page.enable did not answer in time (the tab is wedged or busy)."""
        if not self._page_enabled:
            return True
        return self._page_ready.wait(self.PAGE_READY_WAIT if timeout is None else timeout)

    # ------------------------------------------------------------- child sessions --
    def attach_children(self, on_attach=None):
        """Attach cross-origin frames and workers (and their children) as CDP sessions.

        Children start paused (`waitForDebuggerOnStart`), so the reader enables Network
        and Page and resumes them without waiting for a reply. Idempotent; a pooled connection
        keeps its children across steps.
        """
        with self._cond:
            if on_attach is not None:
                self._child_cb = on_attach
            if self._autoattach:
                return
            self._autoattach = True

        def armed(_m):
            with self._cond:
                self._autoattach_ready = True
                self._cond.notify_all()

        self.notify("Target.setAutoAttach",
                    {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
                    on_reply=armed)

    def wait_children(self, timeout=1.0, quiet=0.12):
        """Wait (bounded) until setAutoAttach answered and its first attachments settled."""
        end = time.time() + timeout
        with self._cond:
            while not self._autoattach_ready:
                remain = end - time.time()
                if remain <= 0:
                    break
                self._cond.wait(remain)
            while True:
                now = time.time()
                remain = end - now
                if remain <= 0:
                    break
                wait = self._last_attach + quiet - now
                if wait <= 0:
                    break
                self._cond.wait(min(remain, wait))
            return len(self.children)

    def start_network(self, wait=False):
        """Enable Network for the connection tracker and request log, over all sessions.

        With `wait=False` (acting commands) it is sent, not awaited: tracking must not
        slow an ordinary click. With `wait=True` (capture, networkidle) it is confirmed
        before the caller navigates.
        """
        first = not self._net_enabled
        self._net_enabled = True
        self.attach_children()
        if first:
            if wait:
                self.call("Network.enable")
            else:
                self.notify("Network.enable")
            for sid in list(self.children):
                self.notify("Network.enable", session_id=sid)

    def _on_child_attached(self, p, parent_sid):
        sid = p.get("sessionId")
        if not sid:
            return
        ti = p.get("targetInfo") or {}
        info = {"type": ti.get("type", ""), "targetId": ti.get("targetId", ""),
                "url": ti.get("url", ""), "parentSession": parent_sid}
        with self._cond:
            self.children[sid] = info
            self._last_attach = time.time()
            self._cond.notify_all()
        if not self._alive:
            return
        try:
            self.notify("Target.setAutoAttach",
                      {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
                      session_id=sid)
            if self._net_enabled:
                self.notify("Network.enable", session_id=sid)
            if info["type"] in ("iframe", "page", "webview"):
                self.notify("Page.enable", session_id=sid)
            self.notify("Runtime.runIfWaitingForDebugger", session_id=sid)
        except Exception:
            pass
        cb = self._child_cb
        if cb is not None:
            try:
                cb(info)
            except Exception:
                pass

    def _drop_child(self, sid):
        self.children.pop(sid, None)
        self.tracker.session_gone(sid)
        for s, info in list(self.children.items()):
            if info.get("parentSession") == sid:
                self._drop_child(s)

    def _on_child_detached(self, p):
        sid = p.get("sessionId")
        if not sid:
            return
        with self._cond:
            self._drop_child(sid)
            self._cond.notify_all()

    def begin_command(self):
        """Start a command: a click's `navigated` describes this command only."""
        with self._cond:
            self._nav = False
            self._cond.notify_all()

    def set_dialog_policy(self, on_dialog=None, text=None):
        """`--on-dialog accept|dismiss` + prompt text; None means the 300 ms default."""
        if on_dialog is None and text is not None:
            on_dialog = "accept"
        pending = None
        with self._cond:
            self._dialog_policy = on_dialog
            self._dialog_text = text
            if on_dialog is not None and self._pending is not None:
                pending = self._pending
        if pending is not None:
            self._answer_dialog(pending)

    def dialogs(self):
        """Snapshot of every completed dialog record seen on this connection."""
        with self._cond:
            return list(self._dialogs)

    def take_observations(self, wait_open=0.0, dialog_wait=1.0):
        """Dialogs/opened tabs/navigation observed since the last report, and clear them."""
        end = time.time() + dialog_wait
        with self._cond:
            while self._pending is not None:
                remain = end - time.time()
                if remain <= 0:
                    break
                self._cond.wait(remain)
            if wait_open and self._window_opens:
                open_end = time.time() + wait_open
                while self._window_opens:
                    remain = open_end - time.time()
                    if remain <= 0:
                        break
                    self._cond.wait(remain)
                self._window_opens.clear()
            out = {"dialogs": list(self._dialogs), "opened": list(self._opened),
                   "navigated": self._nav}
            self._dialogs.clear()
            self._opened.clear()
            self._nav = False
        return out

    # ----------------------------------------------------------- event observers --
    def _observe(self, m):
        method = m.get("method")
        if not method:
            return
        sid = m.get("sessionId")
        if method.startswith("Network."):
            self.tracker.feed(m, (self.children.get(sid) or {}).get("targetId") if sid else None)
        elif method == "Page.frameNavigated":
            f = (m.get("params") or {}).get("frame") or {}
            self.tracker.navigated(f.get("id"), f.get("loaderId"), main=not sid and not f.get("parentId"))
        elif method == "Page.frameDetached" and (m.get("params") or {}).get("reason") != "swap":
            self.tracker.frame_gone(m["params"].get("frameId"))
        if method == "Target.attachedToTarget":
            self._on_child_attached(m.get("params") or {}, sid)
            return
        if method == "Target.detachedFromTarget":
            self._on_child_detached(m.get("params") or {})
            return
        if method == "Page.javascriptDialogOpening":
            self._on_dialog_opening(m.get("params") or {}, sid)
            return
        if method == "Page.javascriptDialogClosed":
            self._on_dialog_closed(m.get("params") or {})
            return
        if method == "Page.windowOpen":
            # a window.open from a cross-origin frame arrives on that frame's session
            p = m.get("params") or {}
            with self._cond:
                self._window_opens.append(p.get("url", ""))
                self._cond.notify_all()
            return
        if sid:
            return
        if method == "Target.targetCreated":
            ti = (m.get("params") or {}).get("targetInfo") or {}
            opener = ti.get("openerId")
            with self._cond:
                child_targets = {i.get("targetId") for i in self.children.values()}
                matches = bool(opener and self.target_id
                               and (opener == self.target_id or opener in child_targets))
                if matches and self._discover_armed:
                    url = self._window_opens.pop(0) if self._window_opens else ""
                    url = url or ti.get("url", "")
                    self._opened.append({"id": ti.get("targetId", ""), "url": url})
                    self._cond.notify_all()
        elif method == "Target.targetInfoChanged":
            ti = (m.get("params") or {}).get("targetInfo") or {}
            tid = ti.get("targetId")
            url = ti.get("url", "")
            if tid and url:
                with self._cond:
                    for o in self._opened:
                        if o.get("id") == tid and not o.get("url"):
                            o["url"] = url
                            self._cond.notify_all()
                            break
        elif method == "Page.frameNavigated":
            frame = (m.get("params") or {}).get("frame") or {}
            if not frame.get("parentId"):
                with self._cond:
                    self._nav = True
                    self._cond.notify_all()
        elif method in ("Page.navigatedWithinDocument", "Page.frameRequestedNavigation"):
            p = m.get("params") or {}
            if self.target_id and p.get("frameId") != self.target_id:
                return                  # an iframe of the page went somewhere, not the page
            if p.get("disposition", "currentTab") != "currentTab":
                return
            with self._cond:
                self._nav = True
                self._cond.notify_all()

    def _on_dialog_opening(self, p, session_id=None):
        rec = {"type": p.get("type"), "message": p.get("message", ""),
               "answered": False, "timer": None, "session": session_id}
        with self._cond:
            self._pending = rec
            explicit = self._dialog_policy is not None
            self._cond.notify_all()
        if explicit:
            self._answer_dialog(rec)
            return
        timer = threading.Timer(self.DIALOG_GRACE, self._answer_dialog, args=(rec,))
        timer.daemon = True
        with self._cond:
            if self._pending is rec and not rec["answered"]:
                rec["timer"] = timer
                timer.start()

    def _answer_dialog(self, rec):
        send = None
        timer = None
        session = rec.get("session")
        with self._cond:
            timer = rec.get("timer")
            if self._pending is rec and not rec.get("answered"):
                rec["answered"] = True
                if self._dialog_policy is not None:
                    accept = self._dialog_policy == "accept"
                else:
                    accept = rec.get("type") == "beforeunload"
                send = {"accept": bool(accept), "promptText": self._dialog_text or ""}
        if timer is not None:
            timer.cancel()
        if send is not None:
            try:
                self.notify("Page.handleJavaScriptDialog", send, session_id=session)
            except Exception:
                pass

    def _on_dialog_closed(self, p):
        timer = None
        out = None
        with self._cond:
            rec = self._pending
            if rec is None:
                return
            self._pending = None
            timer = rec.get("timer")
            rec["timer"] = None
            out = {"type": rec["type"], "message": rec["message"],
                   "action": "accepted" if p.get("result") else "dismissed",
                   "by": "policy" if rec.get("answered") else "other"}
            if rec["type"] == "prompt":
                out["text"] = p.get("userInput", "")
            self._dialogs.append(out)
            self._cond.notify_all()
        if timer is not None:
            timer.cancel()

    def _resolve_dialog(self, wait=1.0):
        with self._cond:
            rec = self._pending
        if rec is None:
            return
        self._answer_dialog(rec)
        end = time.time() + wait
        with self._cond:
            while self._pending is not None:
                remain = end - time.time()
                if remain <= 0:
                    break
                self._cond.wait(remain)
