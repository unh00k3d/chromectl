#!/usr/bin/env python3
"""
chromectl - a friendly command-line client for the Chrome DevTools Protocol.

Talks to a Chrome/Chromium instance started with --remote-debugging-port.
Everything is CDP under the hood; this just wraps it in ergonomic subcommands.

Quick start:
    # 1. launch Chrome:
    chromectl start

    # 2. use it:
    chromectl list
    chromectl open https://example.com
    chromectl eval example "document.title"
    chromectl capture https://news.ycombinator.com --type document --bodies
    chromectl watch example
    chromectl raw browser Browser.getVersion
    chromectl proto Network.getResponseBody
    chromectl repl example
"""
import argparse
import base64
import contextlib
import io
import json
import math
import os
import queue
import sys
import threading
import time
from urllib.parse import urlsplit

import websocket  # websocket-client

from . import dom, netlog, png, reading, session
from .session import CDP, CDPError, CDPTimeout

# Lazy rich. Importing rich costs ~30-40ms and is only ever needed to render for
# a human. Agents run with --json and never touch it, so we defer every rich
# import until something actually prints. `console`/`err` are proxies that build
# the real Console on first use; the display classes are self-replacing shims
# (each is used only as a constructor, so this needs no call-site changes).
class _LazyConsole:
    def __init__(self, **kw):
        self._kw = kw
        self._real = None

    def __getattr__(self, name):
        if self._real is None:
            from rich.console import Console
            self._real = Console(**self._kw)
        return getattr(self._real, name)


# emoji=False: `:x:` in a page's text is text
console = _LazyConsole(emoji=False)
err = _LazyConsole(stderr=True, style="red", emoji=False)


_RICH_LOCK = threading.Lock()


def _rich_shim(name, module):
    def shim(*args, **kwargs):
        import importlib
        with _RICH_LOCK:
            obj = globals().get(name)
            if getattr(obj, "__name__", None) == "shim":
                obj = getattr(importlib.import_module(module), name)
                globals()[name] = obj      # swap the shim out; later calls are direct
        return obj(*args, **kwargs)
    return shim


Table = _rich_shim("Table", "rich.table")
JSON = _rich_shim("JSON", "rich.json")
Panel = _rich_shim("Panel", "rich.panel")
Rule = _rich_shim("Rule", "rich.rule")
Syntax = _rich_shim("Syntax", "rich.syntax")


def esc(text):
    """Text from a page, a URL or the user, made safe to put inside rich markup.

    Rich reads `[pdf]` as a style tag and drops it, and `[/b]` is a crash. Every string
    we did not write ourselves goes through here before it is interpolated."""
    from rich.markup import escape
    return "" if text is None else escape(str(text))


def out_json(obj):
    """Print plain (pipeable) JSON to stdout."""
    print(json.dumps(obj, indent=2, default=str))


class UserError(RuntimeError):
    """A failure caused by the request itself (bad target, timeout, JS throw).

    Carries a machine-readable `kind` so --json callers can branch on it instead
    of scraping prose. Raised instead of exiting so a `run` step can fail alone.
    `extra` is what a partly successful command still has to report; it goes next
    to `error` in the JSON.
    """

    def __init__(self, message, kind="error", **extra):
        super().__init__(message)
        self.kind = kind
        self.extra = extra


class UsageError(UserError):
    """The command line itself could not be parsed."""

    def __init__(self, message, usage=""):
        super().__init__(message, "bad-args")
        self.usage = usage


# The whole `error.kind` vocabulary, in one place. It used to live in three
# hand-written doc lists that had already drifted apart; now the docs are
# generated from this and a unit test greps the source to prove nothing new
# slipped in unlisted.
ERROR_KINDS = {
    "error": "unclassified failure (the default)",
    "bad-args": "the arguments contradict each other or are missing",
    "no-instance": "no managed instance by that name/port (see: chromectl instances)",
    "no-target": "no target matched, or the one that did can't be driven",
    "not-found": "the thing named does not exist (a file, a binary, an element)",
    "exists": "something with that name/port is already there",
    "timeout": "gave up waiting",
    "js-exception": "the page's JavaScript threw",
    "no-snapshot": "no saved snapshot for this instance (run: chromectl snapshot)",
    "no-history": "nothing to go back/forward to",
    "no-storage": "the target has no accessible web storage",
    "close-failed": "the browser refused to close that target",
    "navigation-failed": "the page never loaded: DNS, refused connection, TLS (an HTTP 4xx/5xx is not this)",
    "launch-failed": "the process we started never opened the debug port",
    "missing-dep": "an external tool this command needs is not installed",
    "tool-failed": "an external tool ran but failed",
    "mismatch": "the field did not end up holding the requested value (see expected and actual)",
    "connection": "nothing reachable on that host:port",
    "cdp": "the browser rejected the command (its own message is passed through)",
}


def emit(a, payload, render=None):
    """Agent mode prints the payload as JSON; human mode runs the rich renderer.

    Every command funnels its result through here, so `--json` means the same
    thing everywhere: one JSON value on stdout, nothing else.
    """
    if getattr(a, "json", False):
        out_json(payload)
    elif render is not None:
        render()
    return payload


# --------------------------------------------------------------------------
# HTTP discovery endpoints
# --------------------------------------------------------------------------
def _http(host, port, path, method="GET", parse=True):
    # The debug endpoints are plain HTTP on localhost returning tiny JSON, so we
    # speak the protocol over a raw socket rather than importing urllib.request
    # — which drags in ssl+email+http.client and costs ~40ms at import, the
    # single biggest chunk of our boot. socket is already loaded (websocket uses
    # it), so this is nearly free. On >=400 we pass the body through as the error
    # detail, exactly as before ("No such target id", "Not supported", …).
    req = (f"{method} {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
           f"Accept: */*\r\n\r\n").encode()
    with session.tcp_connect(host, port, timeout=10) as s:
        s.sendall(req)
        buf = bytearray()
        # 1) read until the header block is complete
        while b"\r\n\r\n" not in buf:
            b = s.recv(65536)
            if not b:
                break
            buf += b
        head, _, body = bytes(buf).partition(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        headers = {}
        for l in lines[1:]:
            k, _, v = l.partition(b":")
            headers[k.strip().lower()] = v.strip()
        # 2) read the rest of the body: Content-Length, chunked, or to-EOF
        clen = headers.get(b"content-length")
        chunked = headers.get(b"transfer-encoding", b"").lower() == b"chunked"
        body = bytearray(body)
        if clen is not None:
            need = int(clen)
            while len(body) < need:
                b = s.recv(65536)
                if not b:
                    break
                body += b
            body = body[:need]
        elif chunked:
            while not body.rstrip().endswith(b"0"):   # crude but the terminator is 0\r\n\r\n
                if b"0\r\n\r\n" in body:
                    break
                b = s.recv(65536)
                if not b:
                    break
                body += b
            body = _dechunk(bytes(body))
        else:                                          # no length hint: read to close
            while True:
                b = s.recv(65536)
                if not b:
                    break
                body += b
    status = lines[0].decode("latin-1").split(" ", 2) if lines else []
    code = int(status[1]) if len(status) > 1 and status[1].isdigit() else 0
    reason = status[2] if len(status) > 2 else ""
    text = bytes(body).decode("utf-8", "replace")
    if code >= 400:
        detail = text.strip()[:400]
        raise CDPError(f"{code} {reason}".strip() + (f": {detail}" if detail else ""))
    if not parse:                       # /json/close answers in prose: "Target is closing"
        return text
    return json.loads(text) if text.strip() else {}


def _dechunk(body):
    out = bytearray()
    while body:
        size_line, _, rest = body.partition(b"\r\n")
        try:
            size = int(size_line.split(b";")[0], 16)
        except ValueError:
            break
        if size == 0:
            break
        out += rest[:size]
        body = rest[size + 2:]        # skip the chunk data and its trailing CRLF
    return bytes(out)


def list_targets(host, port):
    return _http(host, port, "/json/list")


def browser_ws(host, port):
    return _http(host, port, "/json/version")["webSocketDebuggerUrl"]


def _target_ws(t):
    """The per-target debugger url, or a clean error saying why there isn't one.

    Not every target can be driven: one that is closing, or a kind the browser
    won't hand out a session for, simply arrives without the key. Subscripting
    it blind turned that into a KeyError traceback.
    """
    ws = t.get("webSocketDebuggerUrl")
    if not ws:
        raise UserError(
            f"target {str(t.get('id', ''))[:16]} (type {t.get('type', '?')}) exposes no "
            f"debugger url — it can't be driven; see: chromectl list", "no-target")
    return ws


# Chrome's own error page has a status too when the server answered, with a 404 and an empty
# body for one. It is 0 when no answer came.
NAV_STATE_JS = """[location.href, document.readyState, /^(http|chrome-error)/.test(location.protocol) &&
  (performance.getEntriesByType('navigation')[0] || {}).responseStatus || null]"""


def _await_load(host, port, t, want, timeout=10):
    """Wait for a freshly created target to actually be the page that was asked for.

    `Target.createTarget` returns as soon as the target exists, which is before it
    has navigated: it still reports `about:blank`, an empty url, and no title. Any
    command that ran straight afterwards — the documented `run --step 'open URL'
    --step 'read'` pattern — could read the blank page instead. So settle first,
    then re-read the target so the caller gets the real url and title.

    Returns (target, state): state has `loaded`, the HTTP `status` (None when there is
    none) and `failed`, True when Chrome shows its own error page instead of the site.
    A page that never finishes loading is not a failure; it is `loaded: False`.
    """
    state = {"loaded": False, "status": None, "failed": False}
    ws = t.get("webSocketDebuggerUrl")
    if not ws:
        return t, state
    blank = want.startswith("about:")
    c = CDP(ws)
    try:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                r = c.call("Runtime.evaluate", {"expression": NAV_STATE_JS, "returnByValue": True})
                href, ready, status = r["result"]["value"]
                if not href.startswith("about:"):
                    state["status"] = status       # known before the page has finished loading
                if ready == "complete" and (blank or not href.startswith("about:")):
                    failed = href.startswith("chrome-error:") and not status
                    state = {"loaded": not failed, "status": status, "failed": failed}
                    break
            except (CDPError, KeyError, TypeError, ValueError):
                pass                       # mid-navigation: the context can go away
            time.sleep(0.1)
    finally:
        c.close()
    for cand in list_targets(host, port):  # url and title are populated now
        if cand["id"] == t["id"]:
            return cand, state
    return t, state


def _require_url(url):
    """Chrome takes `example.com` for no URL at all, and `localhost:3000` for one with the
    scheme `localhost`. Both end in a blank tab, so refuse them and name the likely URL."""
    import re
    host_port = re.match(r"([^/?#:]+):\d+([/?#]|$)", url)
    if re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", url) and not host_port:
        return
    host = host_port[1] if host_port else re.split(r"[/?#]", url)[0]
    scheme = "http" if host == "localhost" or re.fullmatch(r"[\d.]+", host) else "https"
    raise UserError(f"{url!r} is not a URL — did you mean {scheme}://{url} ?", "bad-args")


def open_tab(host, port, url):
    """Open a tab and wait for its page. Returns (target, state) as _await_load does.

    Raises `navigation-failed` when the browser could not reach the site, and then
    leaves no tab behind."""
    _require_url(url)
    t = new_target(host, port, url)
    done = False
    try:
        t, state = _await_load(host, port, t, url)
        if state["failed"]:
            # The error page does not carry the network error, so ask for it. This is also
            # a second attempt: if it gets through, the failure was a passing one.
            c = CDP(_target_ws(t))
            try:
                why = c.call("Page.navigate", {"url": url}).get("errorText")
            finally:
                c.close()
            if not why:
                t, state = _await_load(host, port, t, url)
            if why or state["failed"]:
                raise UserError(f"{url} did not load: {why or 'the browser shows an error page'}",
                                "navigation-failed", url=url)
        done = True
        return t, state
    finally:
        if not done:
            close_target(host, port, t["id"])


def new_target(host, port, url):
    # Use CDP Target.createTarget (url is a JSON string) instead of /json/new?<url>,
    # which would put a raw, space-containing URL into the HTTP request path.
    c = CDP(browser_ws(host, port))
    try:
        tid = c.call("Target.createTarget", {"url": url})["targetId"]
    except CDPError as e:
        # Not every Chromium embedder has a tab model. Electron answers this
        # with "Not supported" — say so in its own words rather than ours, and
        # point at the windows that *are* open.
        raise UserError(
            f"this browser refused Target.createTarget: {e} — it has no tab model; "
            f"drive a window that is already open (see: chromectl list)", "cdp") from None
    finally:
        c.close()
    for _ in range(30):                       # resolve full target info (incl. its WS url)
        for t in list_targets(host, port):
            if t["id"] == tid:
                return t
        time.sleep(0.1)
    raise UserError(f"created target {tid} but it never appeared in /json/list", "no-target")


def _close_target(host, port, tid):
    """Close a target; return (ok, why) so the caller can report the real reason."""
    try:
        _http(host, port, f"/json/close/{tid}", parse=False)
        deadline = time.time() + 2      # the reply only says that it is closing
        while time.time() < deadline and any(t["id"] == tid for t in list_targets(host, port)):
            time.sleep(0.02)
        return True, ""
    except Exception as e:
        return False, str(e)


def close_target(host, port, tid):
    """Teardown-safe close: never raises, so a `finally:` can't mask a real error."""
    return _close_target(host, port, tid)[0]


def get_protocol(host, port):
    """Load the protocol schema: prefer a local cache next to this script, else fetch live."""
    local = os.path.join(os.path.dirname(os.path.abspath(__file__)), "protocol.json")
    if os.path.exists(local):
        with open(local) as f:
            return json.load(f)
    proto = _http(host, port, "/json/protocol")
    try:
        with open(local, "w") as f:
            json.dump(proto, f)
    except Exception:
        pass
    return proto


# --------------------------------------------------------------------------
# CDP session (websocket-client + background reader thread) lives in session.py
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# target resolution
# --------------------------------------------------------------------------
def _attachable(targets):
    """Targets we can open a session on, best first.

    A 'page' wins when there is one; otherwise anything carrying a debugger url
    will do. A Chromium embedder need not have a tab model at all, and its
    windows may come back as 'webview' or 'other' — insisting on 'page' there
    means reporting "nothing open" at a browser full of windows.
    """
    ok = [t for t in targets if t.get("webSocketDebuggerUrl") and t.get("type") != "browser"]
    return [t for t in ok if t.get("type") == "page"] or ok


def resolve(host, port, match, require_page=True):
    """Turn a user-supplied match (id / id-prefix / url or title substring /
    'browser' / '' for first attachable target) into a target dict."""
    if match == "browser":
        return {"id": "browser", "type": "browser", "title": "browser",
                "url": "", "webSocketDebuggerUrl": browser_ws(host, port)}
    targets = list_targets(host, port)
    if not match:
        cand = _attachable(targets)
        if not cand:
            kinds = ", ".join(sorted({t.get("type", "?") for t in targets})) or "none"
            raise UserError(f"no attachable target on {host}:{port} "
                            f"(targets present: {kinds}) — see: chromectl list", "no-target")
        return cand[0]
    for t in targets:               # exact id
        if t["id"] == match:
            return t
    for t in targets:               # id prefix
        if t["id"].startswith(match):
            return t
    ml = match.lower()              # url / title substring
    for t in targets:
        if (require_page and t["type"] != "page"):
            continue
        if ml in t.get("url", "").lower() or ml in t.get("title", "").lower():
            return t
    for t in targets:               # last resort: any type
        if ml in t.get("url", "").lower() or ml in t.get("title", "").lower():
            return t
    raise UserError(f"no target matching {match!r}", "no-target")


# --- connection pooling, active only during `run` and in the daemon ---
_RUN_ACTIVE = False
_RUN_POOL = {}   # ws_url -> CDP
_POOL_LOCK = threading.RLock()
_POOL_PENDING = {}          # ws_url -> Event while one thread is connecting
_LOCK_WAIT_GUARD = threading.Lock()
_LOCK_WAITING = {}          # thread ident -> _CmdLock that thread is blocked on
POOL_LOCK_TIMEOUT = 120.0


def _get_pooled(ws, t):
    """Return the one pooled connection for ws, creating it once even under races."""
    while True:
        with _POOL_LOCK:
            c = _RUN_POOL.get(ws)
            if c is not None and not getattr(c, "_alive", True):
                _RUN_POOL.pop(ws, None)
                c = None
            if c is not None:
                return c
            ev = _POOL_PENDING.get(ws)
            if ev is None:
                ev = threading.Event()
                _POOL_PENDING[ws] = ev
                creator = True
            else:
                creator = False
        if creator:
            try:
                c = _attach(ws, t)
                c._pooled = True
                with _POOL_LOCK:
                    _RUN_POOL[ws] = c
                return c
            finally:
                with _POOL_LOCK:
                    _POOL_PENDING.pop(ws, None)
                    ev.set()
        ev.wait(timeout=35)


def _acquire_pooled_lock(c, wait=POOL_LOCK_TIMEOUT):
    """Take c's per-command reentrant lock, refusing a wait-for cycle up front."""
    lock = c._cmd_lock
    me = threading.get_ident()
    if lock.owner() == me:
        lock.acquire()
        return
    with _LOCK_WAIT_GUARD:
        cur = lock.owner()
        seen = set()
        while cur is not None and cur not in seen:
            if cur == me:
                raise UserError(
                    "deadlock avoided: two commands hold tabs the other needs — "
                    "connect to one tab at a time or release a held connection first",
                    "timeout")
            seen.add(cur)
            nxt = _LOCK_WAITING.get(cur)
            if nxt is None:
                break
            cur = nxt.owner()
        _LOCK_WAITING[me] = lock
    try:
        ok = lock.acquire(timeout=wait)
    finally:
        with _LOCK_WAIT_GUARD:
            if _LOCK_WAITING.get(me) is lock:
                _LOCK_WAITING.pop(me, None)
    if not ok:
        raise UserError(f"waited {wait:.3g}s for another command to finish on this tab "
                        f"(they run one at a time per tab)", "timeout")


def _release_pool_locks():
    """Release every pooled-connection lock the current thread still holds."""
    me = threading.get_ident()
    with _POOL_LOCK:
        for c in _RUN_POOL.values():
            if c._cmd_lock.owner() == me:
                c._idle = True
    session._CmdLock.release_thread()


WEDGED_HINT = ("the tab is blocked by a JavaScript dialog (or is busy) — recover with "
               "`chromectl goto URL` or `chromectl reload`")
TIMEOUT_MARGIN = 0.25   # lets a command's own poll notice its timeout before a call does


def _wait_ready(c, timeout=None):
    """Wait for the tab to answer. A page busy with its own script looks the same as one
    blocked by a dialog, so give it time, but no more than the command itself has."""
    if c.wait_page_ready(None if timeout is None else min(timeout, c.PAGE_READY_WAIT)):
        return
    if getattr(c, "_pooled", False):
        c._idle = True
    else:
        c.close()
    raise CDPTimeout(WEDGED_HINT)


def connect(host, port, match, require_page=True, allow_wedged=False, timeout=None):
    begun = time.time()
    t = resolve(host, port, match, require_page)
    ws = _target_ws(t)
    if _RUN_ACTIVE:
        while True:
            c = _get_pooled(ws, t)
            _acquire_pooled_lock(c, POOL_LOCK_TIMEOUT if timeout is None
                                 else max(0.0, timeout - (time.time() - begun)))
            if getattr(c, "_alive", True):
                break
            # It died while this command was queued behind it: drop and reconnect.
            c._cmd_lock.release_one()
            with _POOL_LOCK:
                if _RUN_POOL.get(ws) is c:
                    _RUN_POOL.pop(ws, None)
        try:
            c._idle = False
            c.buf.clear()             # start each step with a clean event buffer
            while True:               # drain events that streamed in while idle
                try:
                    c.q.get_nowait()  # (a left-on Page/Network domain keeps emitting)
                except queue.Empty:
                    break
            c.deadline = None
            c.set_dialog_policy(None, None)
            if not allow_wedged:
                _wait_ready(c, timeout)
            c.begun = begun
            c.begin_command()
            return c, t
        except BaseException:
            c._cmd_lock.release_one()
            raise
    c = _attach(ws, t)
    c.deadline = None
    c.set_dialog_policy(None, None)
    if not allow_wedged:
        _wait_ready(c, timeout)
    c.begun = begun
    c.begin_command()
    return c, t


def _attach(ws, t):
    """Connect to a tab, focus it, and observe Page events (all sent, never awaited).

    Chrome renders no frames for a tab in the background, so whatever waits for one hangs
    there (a role lookup took 30 s). Page.enable is sent for the cold/wedged cases too: a
    dialog answers through it, and goto/reload must not wait for it before navigating."""
    c = CDP(ws)
    c.target_id = t.get("id")
    if t.get("type") in ("page", "webview", "iframe"):
        c.attach_page()
    return c


def _apply_dialog_policy(c, a):
    c.set_dialog_policy(getattr(a, "on_dialog", None), getattr(a, "dialog_text", None))


def _report(c, payload, *, navigated=None, wait_open=0.0):
    """Attach the session events observed since the last report to a command's payload."""
    obs = c.take_observations(wait_open=wait_open)
    if obs["dialogs"]:
        payload["dialog"] = obs["dialogs"]
    if obs["opened"]:
        payload["opened"] = obs["opened"]
    if navigated is not None:
        payload["navigated"] = bool(obs["navigated"])
    return obs


def _render_report(obs, navigated=None):
    for d in obs["dialogs"]:
        text = f" text={d['text']!r}" if "text" in d else ""
        console.print(f"[yellow]dialog[/yellow] {esc(d['type'])}: {esc(repr(d['message']))} "
                      f"→ {d['action']}{esc(text)}")
    for o in obs["opened"]:
        console.print(f"[green]opened[/green] {esc(o.get('url', ''))}  [dim]{o['id']}[/dim]")
    if navigated is not None:
        console.print(f"[dim]navigated: {'yes' if navigated else 'no'}[/dim]")


def _note_session(obs):
    for d in obs["dialogs"]:
        text = f" text={d['text']!r}" if "text" in d else ""
        err.print(f"dialog {esc(d['type'])}: {esc(repr(d['message']))} → "
                  f"{d['action']}{esc(text)}")
    for o in obs["opened"]:
        err.print(f"opened {esc(o.get('url', ''))}  {esc(o['id'])}")


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------
def cmd_list(a):
    targets = list_targets(a.host, a.port)
    if getattr(a, "json", False):
        out_json(targets)
        return
    tbl = Table(title=f"targets on {esc(a.host)}:{a.port}", header_style="bold cyan")
    tbl.add_column("type"); tbl.add_column("id", style="dim")
    tbl.add_column("title", max_width=40); tbl.add_column("url", max_width=60)
    for t in targets:
        style = "green" if t["type"] == "page" else ""
        tbl.add_row(esc(t["type"]), t["id"][:16] + "…", esc(t.get("title", "")[:40]),
                    esc(t.get("url", "")[:60]), style=style)
    console.print(tbl)
    console.print(f"[dim]{len(targets)} targets. Use an id-prefix or a url/title substring to select one.[/dim]")


def _surface():
    """Introspect the parser into a compact, structured command list (self-maintaining)."""
    parser = build_parser()
    subact = next(x for x in parser._actions if isinstance(x, argparse._SubParsersAction))
    help_map = {ca.dest: (ca.help or "") for ca in subact._choices_actions}
    by_parser, order = {}, []
    for name, sp in subact.choices.items():
        if id(sp) in by_parser:
            by_parser[id(sp)]["aliases"].append(name)
            continue
        by_parser[id(sp)] = {"command": name, "aliases": [], "sp": sp}
        order.append(id(sp))
    rows = []
    for key in order:
        rec = by_parser[key]
        sp = rec["sp"]
        pos, opts = [], []
        for act in sp._actions:
            if act.dest == "help":
                continue
            if not act.option_strings:
                # show explicit choices (start/stop/list/subscribe, …) so agents
                # see the sub-actions in `cheat`, not just a bare [action]
                mv = act.metavar or (("{" + ",".join(map(str, act.choices)) + "}")
                                     if act.choices else act.dest)
                if act.nargs == "?":
                    pos.append(f"[{mv}]")
                elif act.nargs in ("+", "*"):
                    pos.append(f"{mv}...")
                else:
                    pos.append(f"<{mv}>")
            else:
                flag = act.option_strings[-1]
                if isinstance(act, (argparse._StoreTrueAction, argparse._StoreFalseAction)) or act.nargs == 0:
                    opts.append(flag)
                elif act.choices:
                    opts.append(f"{flag} {{{','.join(map(str, act.choices))}}}")
                else:
                    opts.append(f"{flag} {act.metavar or act.dest.upper()}")
        rows.append({"command": rec["command"], "aliases": rec["aliases"],
                     "args": pos, "options": opts, "help": help_map.get(rec["command"], "")})
    return rows


def cmd_cheat(a):
    rows = _surface()
    if a.json:
        out_json(rows)
        return
    from rich.markup import escape
    console.print("[bold]cdp commands[/bold]  [dim]target = id-prefix | url/title substring | 'browser' | empty=first page[/dim]\n")
    for r in rows:
        alias = f" ({'/'.join(r['aliases'])})" if r["aliases"] else ""
        usage = escape(" ".join(r["args"] + r["options"]))
        console.print(f"[bold cyan]{r['command']}[/bold cyan][dim]{alias}[/dim] {usage}")
        if r["help"]:
            console.print(f"    [dim]{escape(r['help'])}[/dim]")


CHROME_BINARIES = ["google-chrome", "google-chrome-stable", "chromium",
                   "chromium-browser", "chrome", "chrome.exe"]


def find_chrome():
    """Path of a Chrome/Chromium to launch, or None: PATH first, then the places the
    macOS and Windows installers use (neither of them puts Chrome on PATH)."""
    import platform
    import shutil
    for name in CHROME_BINARIES:
        hit = shutil.which(name)
        if hit:
            return hit
    places = []
    if platform.system() == "Darwin":
        for root in ("/Applications", os.path.expanduser("~/Applications")):
            places += [os.path.join(root, f"{app}.app", "Contents", "MacOS", app)
                       for app in ("Google Chrome", "Chromium")]
    elif platform.system() == "Windows":
        for var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            root = os.environ.get(var)
            if root:
                places += [os.path.join(root, vendor, "Application", "chrome.exe")
                           for vendor in (os.path.join("Google", "Chrome"), "Chromium")]
    return next((p for p in places if os.path.isfile(p)), None)


def _default_profile_dir():
    """Best-effort location of the user's real Chrome/Chromium user-data-dir."""
    import platform
    home = os.path.expanduser("~")
    if platform.system() == "Darwin":
        return os.path.join(home, "Library", "Application Support", "Google", "Chrome")
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA", os.path.join(home, "AppData", "Local"))
        return os.path.join(base, "Google", "Chrome", "User Data")
    for name in ("google-chrome", "google-chrome-stable", "chromium"):
        d = os.path.join(home, ".config", name)
        if os.path.isdir(d):
            return d
    return os.path.join(home, ".config", "google-chrome")


# --- instance registry (managed Chrome processes) ---
# CHROMECTL_STATE lets a test (or a sandbox) point the registry somewhere else,
# so a subprocess-driven run never touches the user's real instances.
STATE_FILE = os.environ.get("CHROMECTL_STATE") or os.path.expanduser("~/.chromectl/instances.json")


def _inst_kind(i):
    """What's on the other end: 'chrome' or 'app'. Entries predating the field are Chrome."""
    return i.get("kind", "chrome")


def _inst_managed(i):
    """Did *we* spawn this process? Entries predating the field were all ours."""
    return i.get("managed", True)


_STATE_LOCK = threading.RLock()


@contextlib.contextmanager
def _instances_locked():
    """Serialize read-modify-write of the registry across threads and processes."""
    with _STATE_LOCK:
        d = os.path.dirname(STATE_FILE)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(STATE_FILE + ".lock", "a+") as lf:
            try:
                import fcntl
                fcntl.flock(lf, fcntl.LOCK_EX)
            except (ImportError, OSError):
                pass
            try:
                yield
            finally:
                with contextlib.suppress(ImportError, OSError):
                    import fcntl
                    fcntl.flock(lf, fcntl.LOCK_UN)


def _load_instances():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return []


def _save_instances(items):
    """Write the whole registry atomically so concurrent readers never see half a file."""
    import tempfile
    d = os.path.dirname(STATE_FILE) or "."
    os.makedirs(d, exist_ok=True)
    with _STATE_LOCK:
        fd, tmp = tempfile.mkstemp(prefix=".instances-", suffix=".tmp", dir=d)
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(items, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, STATE_FILE)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise


def _port_alive(host, port):
    try:
        _http(host, port, "/json/version")
        return True
    except Exception:
        return False


def _free_port(host, start=9222, span=200):
    import socket
    bind_host = "127.0.0.1" if host in ("localhost", "127.0.0.1", "") else host
    for p in range(start, start + span):
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((bind_host, p))
                return p
            except OSError:
                continue
    raise CDPError(f"no free port in {start}..{start + span}")


def _find_instance(sel):
    """Resolve a name or port string to a registry entry (or None)."""
    for i in _load_instances():
        if i.get("name") == sel or str(i.get("port")) == str(sel):
            return i
    return None


# --- chrome flags: user-supplied extras + proxy ---
def _switch_name(flag):
    return flag.split("=", 1)[0]


def _switch_value(flags, name):
    for f in flags:
        if _switch_name(f) == name:
            return f.split("=", 1)[1] if "=" in f else ""
    return None


def _merge_chrome_flags(base, extra):
    """Fold user flags into ours. Same switch twice = the user's value wins, in place."""
    out = list(base)
    for arg in extra:
        for idx, cur in enumerate(out):
            if _switch_name(cur) == _switch_name(arg):
                out[idx] = arg
                break
        else:
            out.append(arg)
    return out


def _extra_chrome_args(a):
    """--chrome-arg X (repeatable) plus anything after a bare `--`."""
    extra = []
    for arg in (a.chrome_arg or []):
        extra.append(arg if arg.startswith("-") else "--" + arg)
    for arg in (a.chrome_args or []):
        if not arg.startswith("-"):
            raise UserError(f"stray argument {arg!r} after `--` — Chrome flags start "
                            f"with a dash", "bad-args")
        extra.append(arg)
    return extra


def _proxy_plan(a):
    """Validate the proxy options up front.

    Returns (chrome_flags, upstream_needing_auth_or_None, registry_fields).
    Chrome takes a proxy but never credentials — it opens a login dialog, which
    is no use headless — so a proxy with a username/password gets a local relay
    (see `_start_relay`) that adds them on the way upstream.
    """
    from . import proxyrelay
    flags, info = [], {}
    if a.proxy and a.proxy_pac:
        raise UserError("--proxy and --proxy-pac are two ways to pick a proxy — keep one",
                        "bad-args")
    if a.proxy_auth and not a.proxy:
        raise UserError("--proxy-auth needs a --proxy to authenticate against", "bad-args")
    if a.proxy_pac:
        flags.append(f"--proxy-pac-url={a.proxy_pac}")
        info["proxy"] = f"pac:{a.proxy_pac}"
    if a.proxy_bypass:
        flags.append(f"--proxy-bypass-list={a.proxy_bypass}")
    if not a.proxy:
        return flags, None, info

    user = password = None
    if a.proxy_auth:
        user, _, password = a.proxy_auth.partition(":")
    try:
        up = proxyrelay.parse_proxy(a.proxy, user, password)
    except ValueError as e:
        raise UserError(str(e), "bad-args") from None
    info["proxy"] = proxyrelay.proxy_str(up)
    if not up["user"]:                              # no credentials: Chrome can do it alone
        flags.append(f"--proxy-server={up['scheme']}://{up['host']}:{up['port']}")
        return flags, None, info
    if up["scheme"] == "socks4":
        raise UserError("SOCKS4 has no password auth — use socks5:// or an http:// proxy",
                        "bad-args")
    return flags, up, info


def _start_relay(up, info, port_hint, quiet=False):
    """Run the authenticating relay for `up`; returns the Chrome flag pointing at it."""
    import subprocess
    relay_port = _free_port("127.0.0.1", start=min(max(port_hint + 1000, 9500), 65000))
    # credentials go through the environment, never argv — argv is world-readable in `ps`
    env = dict(os.environ, CHROMECTL_PROXY_USER=up["user"],
               CHROMECTL_PROXY_PASSWORD=up["password"] or "")
    relay = subprocess.Popen(
        [sys.executable, "-m", "chromectl.proxyrelay", "--listen", str(relay_port),
         "--upstream", f"{up['scheme']}://{up['host']}:{up['port']}"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(30):
        if relay.poll() is not None:
            raise UserError("proxy relay exited immediately — check the --proxy URL",
                            "launch-failed")
        try:
            with session.tcp_connect("127.0.0.1", relay_port, 0.3):
                break
        except OSError:
            time.sleep(0.1)
    else:
        relay.kill()
        raise UserError(f"proxy relay did not come up on 127.0.0.1:{relay_port}",
                        "launch-failed")
    if not quiet:
        console.print(f"[cyan]proxy[/cyan] {esc(info['proxy'])} "
                      f"[dim](authenticating relay on 127.0.0.1:{relay_port}, pid {relay.pid})[/dim]")
    info["relay_pid"], info["relay_port"] = relay.pid, relay_port
    return f"--proxy-server=http://127.0.0.1:{relay_port}"


def _kill_relay(inst):
    """Stop the authenticating relay (if any) that belongs to an instance."""
    import signal
    pid = inst.get("relay_pid")
    if not pid:
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except Exception as e:
        err.print(f"relay pid {pid}: {esc(e)}")


def _launch_flags(a, port, profile):
    """The command line we hand the process we're about to start.

    `profile` is None when we must not dictate one. An app instance exists to
    drive the user's real, logged-in application; --user-data-dir would send it
    to an empty one instead, which defeats the entire point. Isolation stays
    opt-in, via --profile/--ephemeral.

    An app also gets exactly ONE flag from us. The rest are Chrome-shaped and an
    app's own argv parser has every right to choke on them — some treat an
    unknown switch as a file to open. The user can still add any flag with
    --chrome-arg or after a bare `--`, and theirs win. We omit, never forbid.
    """
    flags = [f"--remote-debugging-port={port}"]
    if profile:
        flags.append(f"--user-data-dir={profile}")
    if not getattr(a, "app", None):
        flags += ["--no-first-run", "--no-default-browser-check", "--remote-allow-origins=*"]
        if getattr(a, "stealth", False):
            # Drop the biggest automation tells at launch: --disable-blink-features
            # stops Blink setting navigator.webdriver (and suppresses the infobar),
            # and a real window size hides the 800x600 headless default. The JS
            # fingerprints are handled separately by `hook stealth` (STEALTH_JS).
            # The User-Agent is left honest on purpose (no --user-agent here).
            flags += ["--disable-blink-features=AutomationControlled",
                      "--window-size=1920,1080"]
        elif not a.headful:
            # headless Chrome opens at 756x469, where sites serve their narrow layout
            flags.append("--window-size=1440,900")
        if not a.headful:
            flags.insert(0, "--headless=new")
    return _merge_chrome_flags(flags, _extra_chrome_args(a))


def _is_our_profile(path):
    """Is this a profile directory chromectl makes (or is about to), not one of the user's?

    Asked about the path alone: `start --name X` can take a directory of the user's from
    the registry, where nothing says whose it was."""
    path = os.path.abspath(path)
    ours = os.path.abspath(os.path.expanduser(os.path.join("~", ".chromectl", "profiles")))
    return (path.startswith(ours + os.sep) or path.startswith("/tmp/chromectl-profile-")
            or not os.path.isdir(path))


def _disable_leak_detection(user_data_dir, profile_dir="Default"):
    """Turn off the "change your password" dialog in a Chrome profile.

    After a login with a password from a known breach Chrome opens it as browser UI: no
    CDP event, nothing in the page, and until somebody closes it the tab gets no input,
    while every click still reports success. Preferences we cannot parse are left alone."""
    path = os.path.join(user_data_dir, profile_dir, "Preferences")
    try:
        with open(path, encoding="utf-8") as f:
            prefs = json.load(f)
    except FileNotFoundError:
        prefs = {}
    except (OSError, ValueError):
        return
    section = prefs.setdefault("profile", {}) if isinstance(prefs, dict) else None
    if not isinstance(section, dict) or section.get("password_manager_leak_detection") is False:
        return
    section["password_manager_leak_detection"] = False
    os.makedirs(user_data_dir, mode=0o700, exist_ok=True)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.chromectl-{os.getpid()}"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(prefs, f, ensure_ascii=False)
    os.replace(tmp, path)


def _tail(path, n=800):
    """Last n characters of a log file, for reporting a launch that went nowhere."""
    if not path:
        return ""
    try:
        with open(path, errors="replace") as f:
            return f.read()[-n:].strip()
    except Exception:
        return ""


def _version_info(host, port):
    """(kind, browser, agent) for whatever is on that port.

    Electron reports `Browser: Chrome/<version>` just like Chrome does — the
    only honest marker is the Electron token in the user agent, e.g.
    `… Slack/4.33.84 Chrome/114.0.5735.289 Electron/25.3.1 Safari/537.36`.
    One generic substring, deliberately not a table of known applications.
    """
    v = _http(host, port, "/json/version")
    agent = v.get("User-Agent", "")
    return ("app" if "Electron/" in agent else "chrome"), v.get("Browser", ""), agent


def cmd_start(a):
    import shutil
    import subprocess
    import tempfile
    if a.app and a.binary:
        raise UserError("--app and --binary both name the executable — keep one", "bad-args")
    if a.app:
        binary = shutil.which(a.app) or (a.app if os.path.isfile(a.app) else None)
        if not binary:
            raise UserError(f"no such executable: {a.app}", "not-found")
        if a.copy_profile or a.from_profile:
            raise UserError("--copy-profile clones a Chrome profile; an app instance "
                            "already has its own (drop the flag, or use --profile)", "bad-args")
    else:
        binary = a.binary or find_chrome()
        if not binary:
            raise UserError("no Chrome/Chromium found on PATH or in the usual install "
                            "locations — pass --binary /path/to/chrome "
                            "(or --app PATH for an Electron app)", "not-found")
    proxy_flags, needs_auth, proxy_info = _proxy_plan(a)   # fail on a bad proxy before anything runs
    port = _free_port(a.host) if a.auto_port else a.port
    label = a.name or (f"app-{port}" if a.app else f"chrome-{port}")
    existing = _find_instance(label)
    if a.profile:                                  # explicit dir wins
        profile = os.path.expanduser(a.profile)
    elif a.ephemeral:                              # throwaway, fresh each run
        profile = f"/tmp/chromectl-profile-{port}"
    elif a.app:                                    # an app keeps its OWN data dir — see _launch_flags
        profile = None
    elif existing and existing.get("profile"):     # reuse this instance's previous dir
        profile = existing["profile"]
    else:                                          # stable, persistent per name (logins survive restarts)
        profile = os.path.expanduser(os.path.join("~", ".chromectl", "profiles", label))

    if a.copy_profile or a.from_profile:
        src = a.from_profile or _default_profile_dir()
        if not os.path.isdir(src):
            raise UserError(f"source profile not found: {src}  (pass --from-profile PATH)", "not-found")
        if os.path.abspath(src) == os.path.abspath(profile):
            raise UserError("source and destination profile are the same — pick a different --profile",
                            "bad-args")
        ignore = shutil.ignore_patterns(
            "Cache", "Code Cache", "GPUCache", "ShaderCache", "GraphiteDawnCache",
            "DawnGraphiteCache", "DawnWebGPUCache", "Service Worker", "CacheStorage",
            "Crashpad", "*.log", "Singleton*", "component_crx_cache", "optimization_guide*")
        if not a.json:
            console.print(f"[cyan]copying profile[/cyan] {esc(src)} → {esc(profile)}  "
                          f"[dim](skipping caches; may take a moment)[/dim]")
        try:
            shutil.copytree(src, profile, ignore=ignore, dirs_exist_ok=True, symlinks=True)
        except Exception as e:
            raise UserError(f"copy failed: {e} (close Chrome using that profile first, "
                            f"or point --from-profile at a copy)", "bad-args") from None
        if not a.json:
            console.print("[yellow]note:[/yellow] this profile carries your real cookies/logins — anyone "
                          "who reaches the debug port can act as you. Keep it local; delete when done.")
    extra = _extra_chrome_args(a)
    if a.proxy and any(_switch_name(f) == "--proxy-server" for f in extra):
        raise UserError("--proxy and a hand-passed --proxy-server do the same job — keep one",
                        "bad-args")
    flags = _launch_flags(a, port, profile)            # user flags override ours
    port = int(_switch_value(flags, "--remote-debugging-port") or port)
    copied_to = profile if a.copy_profile or a.from_profile else None
    profile = _switch_value(flags, "--user-data-dir") or profile
    if _port_alive(a.host, port):
        raise UserError(f"port {port} already has a live browser — drive it with "
                        f"`chromectl adopt {port}`, or pick another --port / --auto-port", "exists")
    if profile and not a.app and (profile == copied_to or _is_our_profile(profile)):
        _disable_leak_detection(profile, _switch_value(flags, "--profile-directory") or "Default")
    if needs_auth:
        proxy_flags.append(_start_relay(needs_auth, proxy_info, port, quiet=a.json))
    flags = _merge_chrome_flags(flags, proxy_flags)
    argv = [binary] + flags
    # An app's own stdout/stderr is the only account we'll get of a launch that
    # goes nowhere, so keep it — in a file, not a PIPE, because a chatty app
    # fills the 64K pipe buffer and deadlocks with nobody reading.
    logpath, logfh = None, subprocess.DEVNULL
    if a.app:
        fd, logpath = tempfile.mkstemp(prefix="chromectl-app-", suffix=".log")
        logfh = os.fdopen(fd, "w")
    try:
        proc = subprocess.Popen(argv, stdout=logfh, stderr=subprocess.STDOUT if a.app else logfh,
                                start_new_session=True)
    finally:
        if a.app:
            logfh.close()
    span = a.wait if a.wait is not None else (45.0 if a.app else 12.0)
    deadline = time.time() + span
    while time.time() < deadline:
        if _port_alive(a.host, port):
            name = a.name or (f"app-{port}" if a.app else f"chrome-{port}")
            kind, browser, agent = _version_info(a.host, port)
            inst = {"name": name, "host": a.host, "port": port, "pid": proc.pid,
                    "profile": profile, "headful": bool(a.headful), "binary": binary,
                    "kind": kind, "managed": True, "browser": browser, "agent": agent,
                    "created": time.strftime("%Y-%m-%d %H:%M:%S"), **proxy_info}
            if extra:
                inst["chrome_args"] = extra
            if logpath:
                inst["log"] = logpath
            with _instances_locked():
                stale = [i for i in _load_instances()
                         if (i.get("port") == port and i.get("host") == a.host)
                         or i.get("name") == name]
                for i in stale:
                    # reap a previous run's relay, but never one whose browser is still up
                    # on another port — that browser still needs it to reach the network
                    same_slot = i.get("port") == port and i.get("host") == a.host
                    if same_slot or not _port_alive(i.get("host", "localhost"), i.get("port")):
                        _kill_relay(i)
                items = [i for i in _load_instances() if i not in stale]
                items.append(inst)
                _save_instances(items)

            def render():
                what = "app up" if kind == "app" else "Chrome up"
                where = f"profile {profile}" if profile else "its own profile"
                console.print(f"[green]{esc(what)}[/green] [bold]{esc(name)}[/bold] on {esc(a.host)}:{port}  "
                              f"[dim]({esc(browser) or '?'}, pid {proc.pid}, {esc(where)})[/dim]")
                if kind == "app":
                    console.print("[yellow]note:[/yellow] this is the application's real, "
                                  "signed-in session — anyone who reaches the debug port is you. "
                                  "Keep it on localhost.")
                console.print(f"[dim]target it with:  chromectl -i {esc(name)} <cmd>   (or --port {port})[/dim]")
                if getattr(a, "stealth", False):
                    console.print(f"[dim]stealth flags on; add the JS layer with:  "
                                  f"chromectl --daemon hook stealth   (resident, all tabs)  or, "
                                  f"in a run:  chromectl -i {esc(name)} run "
                                  f"--step 'open about:blank' --step 'hook stealth' --step 'goto URL'[/dim]")

            return emit(a, {"ok": True, "name": name, "host": a.host, "port": port,
                            "pid": proc.pid, "kind": kind, "browser": browser,
                            "profile": profile, "binary": binary,
                            "stealth": bool(getattr(a, "stealth", False))}, render)
        if proc.poll() is not None:            # it died, or handed off and exited
            break
        time.sleep(0.3)
    _kill_relay(proxy_info)
    rc, what = proc.poll(), os.path.basename(binary)
    if rc is not None:
        msg = (f"{what} exited (code {rc}) without opening port {port}. "
               f"If it was already running, a single-instance lock forwards the second "
               f"launch to the first process and drops our flags — quit it fully and retry. "
               f"If it is not Chromium/Electron-based it will not accept "
               f"--remote-debugging-port at all.")
    else:
        msg = (f"{what} is running but never opened port {port} within {span:g}s "
               f"(raise it with --wait SECONDS).")
    tail = _tail(logpath)
    if logpath:
        with contextlib.suppress(OSError):
            os.unlink(logpath)
    raise UserError(msg + (f"\n--- its output ---\n{tail}" if tail else ""), "launch-failed")


def cmd_instances(a):
    items = _load_instances()
    for i in items:
        i["up"] = _port_alive(i.get("host", "localhost"), i.get("port"))
    if a.prune:
        for i in items:
            if not i["up"]:
                _kill_relay(i)
        dead = {(i.get("name"), i.get("host", "localhost"), str(i.get("port")))
                for i in items if not i["up"]}
        with _instances_locked():
            fresh = _load_instances()
            remaining = [i for i in fresh
                         if (i.get("name"), i.get("host", "localhost"), str(i.get("port")))
                         not in dead]
            _save_instances(remaining)
        items = [i for i in items if i["up"]]
    if a.json:
        out_json(items)
        return
    if not items:
        console.print("[dim]no managed instances (start one: chromectl start)[/dim]")
        return
    tbl = Table(header_style="bold cyan", title="chromectl instances")
    cols = ["name", "status", "host:port", "pid", "profile", "started"]
    show_proxy = any(i.get("proxy") for i in items)
    show_kind = any(_inst_kind(i) != "chrome" for i in items)
    if show_kind:
        cols.insert(2, "kind")
    if show_proxy:
        cols.insert(5 + show_kind, "proxy")
    for col in cols:
        tbl.add_column(col)
    for i in items:
        status = "[green]up[/green]" if i["up"] else "[red]down[/red]"
        if not _inst_managed(i):
            status += " [dim](adopted)[/dim]"
        row = [esc(i.get("name", "?")), status]
        if show_kind:
            row.append(_inst_kind(i))
        row += [esc(f"{i.get('host')}:{i.get('port')}"), str(i.get("pid") or "-"),
                esc((i.get("profile") or "-")[-32:])]
        if show_proxy:
            row.append(esc(i.get("proxy", "-")))
        row.append(i.get("created", ""))
        tbl.add_row(*row)
    console.print(tbl)


def _ua_product(agent):
    """The application's own product token out of a user agent, if there is one.

    `… Slack/4.33.84 Chrome/114.0.5735.289 Electron/25.3.1 Safari/537.36` → 'slack'.
    Purely to suggest a default instance name; nothing branches on the result.
    """
    import re
    generic = {"mozilla", "applewebkit", "khtml", "gecko", "chrome", "chromium",
               "headlesschrome", "electron", "safari", "version", "like", "edg", "mobile"}
    # Drop the platform parenthetical — "(X11; Linux x86_64)" is not a product.
    for token in re.sub(r"\([^)]*\)", " ", agent).split():
        if "/" not in token:
            continue                     # a product token is always Name/Version
        name = token.split("/", 1)[0].lower()
        if name and name not in generic and name.isidentifier():
            return name
    return ""


def cmd_adopt(a):
    """Record a debug port somebody else opened, so `-i NAME` works against it.

    We start nothing here, and `stop` will refuse to kill what we did not start —
    on the other end of that port may be the user's real, signed-in application.
    """
    port = int(a.port_arg) if a.port_arg else a.port
    if not _port_alive(a.host, port):
        raise UserError(f"nothing is listening on {a.host}:{port} — start the app with "
                        f"--remote-debugging-port={port} first (it must not already be "
                        f"running: a single-instance lock swallows the flag)", "connection")
    v = _http(a.host, port, "/json/version")
    if not v.get("webSocketDebuggerUrl"):
        raise UserError(f"{a.host}:{port} answers HTTP but is not a DevTools endpoint "
                        f"(no webSocketDebuggerUrl in /json/version)", "connection")
    agent = v.get("User-Agent", "")
    kind = "app" if "Electron/" in agent else "chrome"
    name = a.name or _ua_product(agent) or f"{kind}-{port}"
    with _instances_locked():
        already = next((i for i in _load_instances()
                        if i.get("port") == port and i.get("host") == a.host), None)
        if already and _inst_managed(already) and not a.force:
            raise UserError(f"port {port} is already the managed instance "
                            f"{already.get('name')!r} — drive it with `-i {already.get('name')}` "
                            f"(--force relabels it without forgetting we started it)", "exists")
        clash = _find_instance(name)
        if clash and not a.force:
            raise UserError(f"instance {name!r} already exists on port {clash.get('port')} — "
                            f"pass --name, or --force to replace it", "exists")
        # Whether we started the process is a fact about history, not a label, so
        # re-adopting a port we launched keeps its pid and stays managed. Dropping
        # them would strand a browser we own: `stop` would refuse to touch it and
        # nothing else knows the pid.
        inst = {"name": name, "host": a.host, "port": port,
                "pid": already.get("pid") if already else None,
                "profile": already.get("profile") if already else None,
                "kind": kind, "managed": bool(already and _inst_managed(already)),
                "browser": v.get("Browser", ""), "agent": agent,
                "created": time.strftime("%Y-%m-%d %H:%M:%S")}
        if already and already.get("log"):
            inst["log"] = already["log"]
        items = [i for i in _load_instances()
                 if i.get("name") != name
                 and not (i.get("port") == port and i.get("host") == a.host)]
        items.append(inst)
        _save_instances(items)
    n = len(_attachable(list_targets(a.host, port)))

    def render():
        console.print(f"[green]adopted[/green] [bold]{esc(name)}[/bold] on {esc(a.host)}:{port}  "
                      f"[dim]({esc(inst['browser']) or '?'}, {esc(kind)}, {n} attachable target"
                      f"{'' if n == 1 else 's'})[/dim]")
        if not inst["managed"]:
            console.print(f"[dim]not started by chromectl — `stop {esc(name)}` will refuse "
                          f"to kill it[/dim]")
        console.print(f"[dim]drive it with:  chromectl -i {esc(name)} <cmd>   (or --port {port})[/dim]")

    return emit(a, {**inst, "ok": True, "targets": n}, render)


def cmd_stop(a):
    import signal
    items = _load_instances()
    if a.all:
        targets = list(items)
    else:
        if not a.which:
            raise UserError("say which: a name, a port, or --all", "bad-args")
        hit = _find_instance(a.which)
        if hit:
            targets = [hit]
        elif str(a.which).isdigit():          # a bare port not in the registry
            targets = [{"name": a.which, "host": a.host, "port": int(a.which), "pid": None}]
        else:
            raise UserError(f"no instance named/port {a.which!r} (see: chromectl instances)",
                            "no-instance")
    stopped_keys, forgotten, results = set(), set(), []
    say = (lambda *_: None) if getattr(a, "json", False) else console.print
    for t in targets:
        pid, port, host = t.get("pid"), t.get("port"), t.get("host", "localhost")
        name = t.get("name", "?")
        if not _inst_managed(t) and not a.force:
            # We adopted this one. Behind that port is somebody's real application,
            # and the pkill fallback below would take it down with no warning.
            if a.forget or a.all:
                forgotten.add((host, port))
                results.append({"name": name, "port": port, "action": "forgot"})
                say(f"[yellow]forgot[/yellow] {esc(name)} [dim](port {port}) — "
                    f"not started by chromectl; left running[/dim]")
                continue
            raise UserError(
                f"{name} was adopted, not started by chromectl — it is running as pid "
                f"{pid if pid else 'unknown'} and stopping it would quit the real application. "
                f"Use `stop {name} --forget` to drop it from the registry, or "
                f"`stop {name} --force` to actually kill it.", "bad-args")
        if a.forget:                           # drop the entry, leave the process alone
            forgotten.add((host, port))
            results.append({"name": name, "port": port, "action": "forgot"})
            say(f"[yellow]forgot[/yellow] {esc(name)} [dim](port {port}) — left running[/dim]")
            continue
        ok = False
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
                ok = True
            except ProcessLookupError:
                ok = True                      # already gone
            except Exception as e:
                err.print(f"{esc(name)}: {esc(e)}")
        if not ok or pid is None:
            # A managed app can outlive the pid we recorded: an Electron single-instance
            # lock hands our launch to the first process, which then exits. The port is
            # still ours, and we started it with exactly this flag, so matching on it is safe.
            os.system(f'pkill -f "remote-debugging-port={port}" 2>/dev/null')
        _kill_relay(t)
        msg = f"[green]stopped[/green] {esc(name)} [dim](port {port})[/dim]"
        if a.purge and t.get("profile"):
            import shutil
            import time as _t
            _t.sleep(0.3)                      # let Chrome release the profile
            shutil.rmtree(t["profile"], ignore_errors=True)
            msg += f"  [yellow]purged[/yellow] {esc(t['profile'])}"
        if t.get("log"):
            with contextlib.suppress(OSError):
                os.unlink(t["log"])
        say(msg)
        results.append({"name": name, "port": port, "action": "stopped"})
        stopped_keys.add((host, port))
    gone = stopped_keys | forgotten
    with _instances_locked():
        fresh = _load_instances()
        remaining = [i for i in fresh
                     if (i.get("host", "localhost"), i.get("port")) not in gone]
        _save_instances(remaining)
    if getattr(a, "json", False):
        out_json({"ok": True, "instances": results})


def cmd_version(a):
    v = _http(a.host, a.port, "/json/version")
    return emit(a, v, lambda: console.print(
        Panel(JSON(json.dumps(v)), title="Browser", border_style="cyan")))


def _http_note(status):
    """` HTTP 404` for the human output; nothing when the status is unremarkable."""
    return f" [yellow]HTTP {status}[/yellow]" if status and status >= 400 else ""


def cmd_open(a):
    # wait for it to land: the tab we hand back is immediately readable, and the
    # url/title we report are the page's, not the blank one it started as
    t, state = open_tab(a.host, a.port, a.url)

    def render():
        note = "" if state["loaded"] else " [yellow](still loading)[/yellow]"
        console.print(f"[green]opened[/green] {esc(t.get('url') or a.url)}"
                      f"{_http_note(state['status'])}{note}")
        console.print(f"  id:  [dim]{t['id']}[/dim]")

    return emit(a, {"ok": True, "id": t["id"], "url": t.get("url") or a.url,
                    "title": t.get("title", ""), "loaded": state["loaded"],
                    "status": state["status"]}, render)


def cmd_close(a):
    t = resolve(a.host, a.port, a.target)
    ok, why = _close_target(a.host, a.port, t["id"])
    if not ok:
        raise UserError(f"could not close {t.get('url','')}: {why}", "close-failed")
    return emit(a, {"ok": True, "id": t["id"], "url": t.get("url", "")},
                lambda: console.print(f"[green]closed[/green] {esc(t.get('url',''))}"))


READY_JS = r"""(() => {
  const text = ((document.body && document.body.innerText) || '').trim().length;
  const controls = document.querySelectorAll(
    'a[href],button,input:not([type=hidden]),select,textarea,[role],[tabindex],[contenteditable]').length;
  const busy = !!document.querySelector('[aria-busy=true],[role=progressbar]');
  return {text, controls, busy};
})()"""

BUSY_JS = r"""!!document.querySelector(
  '[aria-busy=true],[role=progressbar],[class*=spinner i],[class*=loading i],[class*=Progress]')"""

UNRENDERED_HINT = "page looks unrendered (SPA?) — try: chromectl wait --network-idle"


def _readiness_hint(pg):
    """A one-line hint when the page looks like an SPA shell that hasn't rendered yet:
    a busy/progress indicator, or almost no text and nothing to interact with."""
    try:
        r = pg.eval(READY_JS) or {}
    except Exception:
        return None
    if r.get("busy") or (r.get("text", 0) < 100 and r.get("controls", 0) == 0):
        return UNRENDERED_HINT
    return None


GOTO_EVENTS = {"load": "Page.loadEventFired", "networkidle": "Page.loadEventFired",
               "domcontentloaded": "Page.domContentEventFired"}
RELOAD_STATE_JS = """[location.href, document.readyState,
  ((performance.getEntriesByType('navigation')[0]) || {}).type]"""


def cmd_goto(a):
    _require_url(a.url)
    c, t = connect(a.host, a.port, a.target, allow_wedged=True)
    _apply_dialog_policy(c, a)
    pg = dom.Page(c)
    recovering = c._page_enabled and not c._page_ready.is_set()
    try:
        deadline = c.begun + a.timeout + TIMEOUT_MARGIN
        c.deadline = deadline
        remaining_ms = lambda: max(0.0, (deadline - time.time()) * 1000)
        c.start_network(wait=(a.wait == "networkidle"))     # before navigating
        nav = c.call("Page.navigate", {"url": a.url})
        why = nav.get("errorText")
        if why == "net::ERR_HTTP_RESPONSE_CODE_FAILURE":
            why = None                     # the server answered: an error status, no body
        # ERR_ABORTED is not a broken site: the response was a download, or a 204.
        if why and why != "net::ERR_ABORTED":
            raise UserError(f"{a.url} did not load: {why}", "navigation-failed",
                            url=a.url, **{"from": t.get("url", "")})
        # A same-document navigation (a hash route) has no loader and fires no load event.
        same_doc = not nav.get("loaderId") and not why
        loaded = same_doc
        status = None
        if not same_doc and not why and a.wait != "none":
            want = GOTO_EVENTS[a.wait]
            for m in session.events(c, deadline):
                if m is None:
                    # Recovering a wedged tab: Page.enable may have answered only after the
                    # load event fired; the committed document's readyState is enough then.
                    if recovering and c._page_ready.is_set():
                        with contextlib.suppress(Exception):
                            st = c.call("Runtime.evaluate",
                                        {"expression": NAV_STATE_JS, "returnByValue": True})
                            if st["result"]["value"][1] == "complete":
                                loaded = True
                                break
                    continue
                if m.get("method") == want:
                    loaded = True
                    break
            c.deadline = time.time() + 1.0 if not loaded else deadline
            with contextlib.suppress(Exception):         # a page already navigating away
                status = pg.eval(NAV_STATE_JS)[2]
            c.deadline = deadline
        out = {"ok": True, "url": a.url, "from": t.get("url", ""), "loaded": loaded,
               "status": status, "sameDocument": same_doc}
        if why:
            out["error"] = why
        if a.wait == "networkidle":
            if loaded:
                try:
                    dom.wait_network_idle(pg, remaining_ms())
                    out["networkIdle"] = True
                except dom.DomError as e:
                    out["networkIdle"] = False
                    out["inflight"] = getattr(e, "extra", {}).get("inflight") or c.tracker.busy_with(5)
            else:
                out["networkIdle"] = False
                out["inflight"] = c.tracker.busy_with(5)
        try:
            if a.wait_for_text:
                dom.wait_text(pg, a.wait_for_text, False, remaining_ms())
            if a.wait_for_selector:
                dom.wait_selector(pg, a.wait_for_selector, False, remaining_ms())
        except dom.JSError as e:
            raise UserError(str(e), "bad-args")
        except dom.DomError as e:
            raise UserError(f"navigated, but {e}", "timeout")
        if not same_doc and a.wait != "none" and not (a.wait_for_text or a.wait_for_selector):
            hint = _readiness_hint(pg)
            if hint:
                out["hint"] = hint
        obs = _report(c, out)

        def render():
            if same_doc:
                state = "(same document)"
            elif not loaded:
                state = "(load not confirmed)"
            elif out.get("networkIdle") is False:
                state = "(loaded, network still busy)"
            else:
                state = "(loaded)"
            console.print(f"[green]navigated[/green] {esc(t.get('url', ''))} → {esc(a.url)} "
                          f"{state}{_http_note(status)}")
            if out.get("inflight"):
                console.print(f"[dim]still in flight: {esc(', '.join(out['inflight']))}[/dim]")
            if out.get("hint"):
                console.print(f"[dim]{out['hint']}[/dim]")
            _render_report(obs)

        return emit(a, out, render)
    finally:
        _note_inflight(c, t)
        c.deadline = None
        try:
            pg.close()
        finally:
            c.close()


def _js_raise(r):
    if "exceptionDetails" in r:
        ex = r["exceptionDetails"]
        raise UserError(ex.get("exception", {}).get("description", ex.get("text", "")), "js-exception")


def _eval_value(c, expr):
    """Evaluate in replMode — top-level let/const may be re-declared across calls, as in
    the DevTools console — and return the value. replMode hands back a top-level promise
    unresolved even with awaitPromise, so await it explicitly."""
    params = {"expression": expr, "returnByValue": False, "awaitPromise": True,
              "userGesture": True, "replMode": True, "objectGroup": "chromectl-eval"}
    try:
        r = c.call("Runtime.evaluate", params)
    except CDPError:                       # a Chrome without replMode
        params.pop("replMode")
        r = c.call("Runtime.evaluate", params)
    _js_raise(r)
    res = r["result"]
    try:
        if res.get("subtype") == "promise":
            r = c.call("Runtime.awaitPromise", {"promiseObjectId": res["objectId"],
                                                "returnByValue": True})
            _js_raise(r)
            res = r["result"]
        elif res.get("objectId"):
            r = c.call("Runtime.callFunctionOn", {"functionDeclaration": "function(){return this}",
                                                  "objectId": res["objectId"], "returnByValue": True})
            if "exceptionDetails" not in r:
                res = {**r["result"], "description": res.get("description")}
    finally:
        try:
            c.call("Runtime.releaseObjectGroup", {"objectGroup": "chromectl-eval"}, timeout=5)
        except Exception:
            pass
    return res.get("value", res.get("description"))


def cmd_eval(a):
    if a.file:
        if a.js:
            raise UserError("give the script either inline or with --file, not both", "bad-args")
        try:
            with open(a.file) as f:
                expr = f.read()
        except OSError as e:
            raise UserError(f"cannot read --file: {e}", "bad-args")
    else:
        js = list(a.js)
        if not js and a.target:          # `eval EXPR`: a lone positional is the script
            js, a.target = [a.target], ""
        if not js:
            raise UserError("give a JS expression, or --file script.js", "bad-args")
        expr = " ".join(js)
    c, t = connect(a.host, a.port, a.target)
    _apply_dialog_policy(c, a)
    c.start_network()
    try:
        val = _eval_value(c, expr)
        _note_session(c.take_observations())

        def render():
            if isinstance(val, (dict, list)):
                console.print(JSON(json.dumps(val)), soft_wrap=True)
            else:
                print(val)

        return emit(a, val, render)
    finally:
        _note_inflight(c, t)
        c.close()


def cmd_html(a):
    pg, t = _dom_page(a)
    try:
        got = reading.html(pg)
        html = got.get("html", "")
        shadows = got.get("shadowRoots", 0)
        if a.out:
            with open(a.out, "w") as f:
                f.write(html)
            payload = {"ok": True, "chars": len(html), "out": a.out}
            if shadows:
                payload["shadowRoots"] = shadows
            return emit(a, payload,
                        lambda: console.print(f"[green]wrote[/green] {len(html)} chars → {esc(a.out)}"))

        def render():
            console.print(Syntax(html[:a.max], "html", theme="ansi_dark", word_wrap=True))
            if len(html) > a.max:
                console.print(f"[dim]… truncated ({len(html)} total). Use --out to save all.[/dim]")

        payload = {"ok": True, "chars": len(html), "html": html}
        if shadows:
            payload["shadowRoots"] = shadows
        return emit(a, payload, render)
    finally:
        _dom_close(pg)


def cmd_text(a):
    pg, t = _dom_page(a)
    try:
        txt, frame_infos = reading.text_frames(pg, getattr(a, "frame", None))
        out = {"ok": True, "chars": len(txt), "text": txt}
        if frame_infos is not None:
            out["frames"] = frame_infos
        if len(txt.strip()) < 100:
            if pg.eval(BUSY_JS):
                out["hint"] = UNRENDERED_HINT

        def render():
            print(txt)
            if out.get("hint"):
                err.print(f"[dim]{out['hint']}[/dim]")

        return emit(a, out, render)
    finally:
        _dom_close(pg)


def cmd_cookies(a):
    c, t = connect(a.host, a.port, a.target)
    try:
        if a.clear:
            c.call("Network.clearBrowserCookies")
            return emit(a, {"ok": True, "cleared": True},
                        lambda: console.print("[green]cleared[/green] all cookies"))
        changed = []
        for spec in a.set:
            if "=" not in spec:
                raise UserError(f"bad --set {spec!r} — use name=value", "bad-args")
            name, value = spec.split("=", 1)
            ck = {"name": name, "value": value, "url": a.url or t.get("url", "")}
            if not ck["url"]:
                raise UserError("no URL for the cookie — pass --url", "bad-args")
            if a.domain:
                ck["domain"] = a.domain
            c.call("Network.setCookie", ck)
            changed.append(name)
        for name in a.delete:
            c.call("Network.deleteCookies", {"name": name,
                                             "url": a.url or t.get("url", "")})
            changed.append(name)
        cookies = c.call("Network.getCookies").get("cookies", [])
        if changed and not a.json:
            console.print(f"[green]updated[/green] {esc(', '.join(changed))}")
        if a.json:
            out_json(cookies)
            return cookies
        tbl = Table(title=f"cookies for {esc(t.get('url',''))}", header_style="bold cyan")
        for col in ("name", "value", "domain", "path", "flags"):
            tbl.add_column(col, max_width=40 if col == "value" else None)
        for ck in cookies:
            flags = " ".join(f for f, on in (
                ("HttpOnly", ck.get("httpOnly")), ("Secure", ck.get("secure")),
                ("Session", ck.get("session")),
                (f"SameSite={ck.get('sameSite')}", ck.get("sameSite"))) if on)
            tbl.add_row(esc(ck["name"]), esc(ck["value"][:40]), esc(ck.get("domain", "")),
                        esc(ck.get("path", "")), flags)
        console.print(tbl)
        console.print(f"[dim]{len(cookies)} cookies[/dim]")
    finally:
        c.close()


TILE_MAX_CSS = 4000.0
TILE_MAX_DEVICE = 16384.0
TILE_MAX_PIXELS = 16_000_000


def _screenshot_tile_height(css_width, dpr):
    """CSS px height of one screenshot tile, bounded by Chrome's device edge and memory."""
    dpr = dpr or 1.0
    device_width = max(1.0, float(css_width) * dpr)
    height = min(TILE_MAX_CSS, TILE_MAX_DEVICE / dpr, (TILE_MAX_PIXELS / device_width) / dpr)
    # a multiple of 20 is a whole number of device px at every common scale (1.1, 1.25, 1.5 …),
    # so no tile begins in the middle of a pixel
    return max(20, int(height // 20) * 20)


def cmd_screenshot(a):
    c, t = connect(a.host, a.port, a.target)
    try:
        c.call("Page.enable")
        params = {"format": "png"}
        if a.full:
            m = c.call("Page.getLayoutMetrics")
            css = m.get("cssContentSize") or m.get("contentSize")
            css_w, css_h = float(css["width"]), float(css["height"])
            dpr_r = c.call("Runtime.evaluate",
                           {"expression": "window.devicePixelRatio || 1", "returnByValue": True})
            dpr = float(dpr_r.get("result", {}).get("value") or 1)
            tile_h = _screenshot_tile_height(css_w, dpr)
            scroll = c.call("Runtime.evaluate",
                            {"expression": "[window.scrollX, window.scrollY]", "returnByValue": True})
            start = scroll.get("result", {}).get("value") or [0, 0]
            if css_h > tile_h:
                tiles = []
                y = 0.0
                while y < css_h - 1e-6:
                    h = min(tile_h, css_h - y)
                    tile_params = {"format": "png", "captureBeyondViewport": True,
                                   "clip": {"x": 0, "y": y, "width": css_w, "height": h, "scale": 1}}
                    tiles.append(base64.b64decode(c.call("Page.captureScreenshot", tile_params)["data"]))
                    y += h
                raw_png = png.join_pngs(tiles)
            else:
                params["clip"] = {"x": 0, "y": 0, "width": css["width"],
                                  "height": css["height"], "scale": 1}
                params["captureBeyondViewport"] = True
                raw_png = base64.b64decode(c.call("Page.captureScreenshot", params)["data"])
            now = c.call("Runtime.evaluate",
                         {"expression": "[window.scrollX, window.scrollY]", "returnByValue": True})
            if (now.get("result", {}).get("value") or [0, 0]) != start:
                c.call("Runtime.evaluate", {
                    "expression": f"window.scrollTo({{left:{start[0]}, top:{start[1]}, behavior:'instant'}})"})
            width, height = png.png_size(raw_png)
            if a.out:
                out = a.out
            else:
                import tempfile
                host = urlsplit(t.get("url", "")).hostname or "page"
                out = os.path.join(tempfile.gettempdir(), f"{host}-{int(time.time() * 1000)}.png")
            with open(out, "wb") as f:
                f.write(raw_png)
            return emit(a, {"ok": True, "out": os.path.abspath(out), "full": True,
                            "width": width, "height": height},
                        lambda: console.print(f"[green]saved[/green] → {esc(out)}"))
        else:
            # Keep a default viewport screenshot in CSS pixels at any device scale factor,
            # so `click --at X,Y` matches its pixels.
            info = c.call("Runtime.evaluate", {
                "expression": "({dpr: window.devicePixelRatio || 1, sx: window.scrollX,"
                              " sy: window.scrollY, w: window.innerWidth, h: window.innerHeight})",
                "returnByValue": True}).get("result", {}).get("value") or {}
            dpr = float(info.get("dpr") or 1)
            if dpr != 1 and info.get("w") and info.get("h"):
                params["clip"] = {"x": info.get("sx", 0), "y": info.get("sy", 0),
                                  "width": info["w"], "height": info["h"], "scale": 1.0 / dpr}
        data = c.call("Page.captureScreenshot", params)["data"]
        if a.out:
            out = a.out
        else:                              # the temp dir, never litter the CWD
            import tempfile
            host = urlsplit(t.get("url", "")).hostname or "page"
            out = os.path.join(tempfile.gettempdir(), f"{host}-{int(time.time() * 1000)}.png")
        with open(out, "wb") as f:
            f.write(base64.b64decode(data))
        return emit(a, {"ok": True, "out": os.path.abspath(out), "full": bool(a.full)},
                    lambda: console.print(f"[green]saved[/green] → {esc(out)}"))
    finally:
        c.close()


def cmd_pdf(a):
    c, t = connect(a.host, a.port, a.target)
    try:
        c.call("Page.enable")
        data = c.call("Page.printToPDF", {"printBackground": True})["data"]
        out = a.out or os.path.join(getattr(a, "cwd", ""), f"page-{int(time.time())}.pdf")
        with open(out, "wb") as f:
            f.write(base64.b64decode(data))
        return emit(a, {"ok": True, "out": os.path.abspath(out)},
                    lambda: console.print(f"[green]saved[/green] → {esc(out)}"))
    finally:
        c.close()


# ---- Tier 1: emulation, input, dialogs, upload, heap ----
# name -> (offline, latency_ms, download_Bps, upload_Bps) | None to disable
THROTTLE = {
    "offline": (True, 0, 0, 0),
    "slow-3g": (False, 400, 50 * 1024, 50 * 1024),
    "fast-3g": (False, 150, 180 * 1024, 84 * 1024),
    "4g":      (False, 20, 500 * 1024, 500 * 1024),
    "none":    None,
}


def cmd_emulate(a):
    c, t = connect(a.host, a.port, a.target)
    applied = []
    try:
        if getattr(a, "clear", False):
            c.call("Emulation.clearDeviceMetricsOverride")
            try:
                c.call("Emulation.clearGeolocationOverride")
            except CDPError:
                pass
            c.call("Emulation.setEmulatedMedia", {"features": []})
            c.call("Network.enable")
            c.call("Network.emulateNetworkConditions",
                   {"offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1})
            return emit(a, {"ok": True, "cleared": True},
                        lambda: console.print("[green]cleared overrides[/green] [dim](note: reverts "
                                              "anyway once a session closes)[/dim]"))
        if a.width and a.height:
            c.call("Emulation.setDeviceMetricsOverride",
                   {"width": a.width, "height": a.height,
                    "deviceScaleFactor": a.scale, "mobile": a.mobile})
            applied.append(f"viewport {a.width}x{a.height}{' mobile' if a.mobile else ''}")
        if getattr(a, "geo", None):
            try:
                lat, lon = (float(x) for x in a.geo.split(","))
            except ValueError:
                raise UserError(f"bad --geo {a.geo!r} — use LAT,LON", "bad-args") from None
            c.call("Emulation.setGeolocationOverride",
                   {"latitude": lat, "longitude": lon, "accuracy": 1})
            applied.append(f"geo {lat},{lon}")
        if getattr(a, "color", None):
            c.call("Emulation.setEmulatedMedia",
                   {"features": [{"name": "prefers-color-scheme", "value": a.color}]})
            applied.append(f"prefers-color-scheme:{a.color}")
        if getattr(a, "ua", None):
            c.call("Emulation.setUserAgentOverride", {"userAgent": a.ua})
            applied.append("user-agent")
        if getattr(a, "throttle", None):
            c.call("Network.enable")
            prof = THROTTLE[a.throttle]
            if prof is None:
                c.call("Network.emulateNetworkConditions",
                       {"offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1})
            else:
                off, lat, down, up = prof
                c.call("Network.emulateNetworkConditions",
                       {"offline": off, "latency": lat,
                        "downloadThroughput": int(down), "uploadThroughput": int(up)})
            applied.append(f"network:{a.throttle}")
        if not applied:
            raise UserError("nothing to emulate — see --help", "bad-args")
        result = {"ok": True, "applied": applied}
        if not getattr(a, "json", False):
            console.print("[green]applied[/green] " + esc("; ".join(applied)))
        if getattr(a, "shot", None):
            c.call("Page.enable")
            data = c.call("Page.captureScreenshot",
                          {"format": "png", "captureBeyondViewport": True})["data"]
            with open(a.shot, "wb") as f:
                f.write(base64.b64decode(data))
            result["shot"] = os.path.abspath(a.shot)
            if not getattr(a, "json", False):
                console.print(f"[green]screenshot[/green] → {esc(a.shot)}")
        if getattr(a, "json", False):
            out_json(result)
            if not getattr(a, "hold", False):
                return result
        if getattr(a, "hold", False):
            if not getattr(a, "json", False):
                console.print("[dim]holding session so overrides persist — Ctrl-C to release[/dim]")
            try:
                while True:
                    time.sleep(0.5)
            except KeyboardInterrupt:
                if not getattr(a, "json", False):
                    console.print("\n[dim]released (overrides revert)[/dim]")
        elif not getattr(a, "shot", None) and not getattr(a, "json", False):
            console.print("[dim]note: CDP overrides revert when this connection closes; "
                          "use --hold to keep them active, or --shot to capture now.[/dim]")
    finally:
        c.close()


def cmd_resize(a):
    # thin wrapper over emulate's device-metrics path
    a.geo = a.color = a.ua = a.throttle = None
    a.clear = False
    cmd_emulate(a)


def _dom_error(e):
    return UserError(str(e), e.kind, **getattr(e, "extra", {}))


def cmd_press(a):
    if a.frame and not a.selector:
        raise UserError("--frame goes with --selector here: the keys go to what has the focus", "bad-args")
    pg, t = _dom_page(a)
    pg.c.start_network()
    try:
        frame = None
        if a.selector:
            try:
                info = dom.focus_selector(pg, a.selector, frame=getattr(a, "frame", None))
                frame = info.get("_page")
            except dom.DomError as e:
                raise _dom_error(e) from None
        try:
            for key in a.keys:             # the first may move the focus: Tab, Enter
                dom.key(pg, key, frame=frame or dom.focused_page(pg))
                frame = None
        except dom.DomError as e:
            raise _dom_error(e) from None
        out = {"ok": True, "pressed": list(a.keys)}
        obs = _report(pg.c, out)

        def render():
            console.print(f"[green]pressed[/green] {esc(' '.join(a.keys))}")
            _render_report(obs)

        return emit(a, out, render)
    finally:
        _note_inflight(pg.c, t)
        _dom_close(pg)


def cmd_type(a):
    if a.frame and not a.selector:
        raise UserError("--frame goes with --selector here: the keys go to what has the focus", "bad-args")
    pg, t = _dom_page(a)
    pg.c.start_network()
    try:
        try:
            if a.selector:
                info = dom.focus_selector(pg, a.selector, frame=getattr(a, "frame", None))
                if not info.get("took"):
                    raise dom.DomError(
                        f"selector {a.selector!r} did not take the focus "
                        f"({info.get('active') or 'nothing'} has it)", "bad-args")
                fpg = info.get("_page") or pg
            else:
                fpg = dom.focused_page(pg)
            act = dom.active_info(fpg)
        except dom.DomError as e:
            raise _dom_error(e) from None
        if not act.get("editable"):
            raise UserError(f"nothing editable is focused ({act.get('desc')} has it)", "bad-args")
        text = " ".join(a.text)
        pg.c.call("Input.insertText", {"text": text})
        if a.enter:
            try:
                dom.key(pg, "Enter", frame=fpg)
            except dom.DomError as e:
                raise _dom_error(e) from None
        out = {"ok": True, "chars": len(text), "enter": bool(a.enter), "focused": act.get("desc")}
        obs = _report(pg.c, out)

        def render():
            console.print(f"[green]typed[/green] {len(text)} chars into {esc(act.get('desc'))}"
                          + (" + Enter" if a.enter else ""))
            _render_report(obs)

        return emit(a, out, render)
    finally:
        _note_inflight(pg.c, t)
        _dom_close(pg)


def cmd_upload(a):
    files = [os.path.abspath(f) for f in a.files]
    for f in files:
        if not os.path.exists(f):
            raise UserError(f"no such file: {f}", "bad-args")
    c, t = connect(a.host, a.port, a.target)
    pg = dom.Page(c)
    try:
        pg.enable("DOM")
        loc = dom.by_selector(pg, a.selector, frame=getattr(a, "frame", None))
        bid = loc.find()
        if bid is None:
            raise UserError(f"selector not found (or not an element): {a.selector}", "not-found")
        fpg = loc.page or pg
        fpg.enable("DOM")
        fpg.c.call("DOM.setFileInputFiles", {"files": files, "backendNodeId": bid},
                   session_id=fpg.session_id)
        return emit(a, {"ok": True, "files": files, "selector": a.selector},
                    lambda: console.print(f"[green]set[/green] {len(files)} file(s) on {esc(a.selector)}"))
    finally:
        _dom_close(pg)


def cmd_dialog(a):
    c, t = connect(a.host, a.port, a.target)
    verb = "accept" if a.accept else "dismiss"
    c.set_dialog_policy(verb, a.text)
    quiet = getattr(a, "json", False)
    seen, read = [], 0
    if not quiet:
        console.print(Panel(f"auto-{verb} JS dialogs on {esc(t.get('url', t['id']))}  —  Ctrl-C to stop",
                            border_style="cyan"))
    try:
        start = time.time()
        while not a.max or time.time() - start <= a.max:
            records = c.dialogs()
            while read < len(records):
                rec = records[read]
                read += 1
                d = {"type": rec.get("type"), "message": rec.get("message", ""),
                     "action": rec.get("action")}
                seen.append(d)
                if not quiet:
                    console.print(f"[yellow]dialog[/yellow] {esc(d['type'])}: "
                                  f"{esc(repr(d['message']))} → [green]{d['action']}[/green]")
            if "__error__" in (c.next(0.05) or {}):      # the tab is gone
                break
    except KeyboardInterrupt:
        if not quiet:
            console.print("\n[dim]stopped[/dim]")
    finally:
        c.close()
    if quiet:
        out_json({"ok": True, "count": len(seen), "dialogs": seen})
    return seen


def cmd_heapsnapshot(a):
    c, t = connect(a.host, a.port, a.target)
    try:
        c.call("HeapProfiler.enable")
        chunks = []
        mid = c.send("HeapProfiler.takeHeapSnapshot", {"reportProgress": False})
        deadline = time.time() + 180
        got = False
        with console.status("[cyan]capturing heap snapshot…[/cyan]"):
            while time.time() < deadline:
                try:
                    m = c.q.get(timeout=1)
                except queue.Empty:
                    if got:
                        break
                    continue
                if "__error__" in m:
                    raise ConnectionError(m["__error__"])
                if m.get("sessionId"):
                    continue                    # a child session's page-level events
                if m.get("method") == "HeapProfiler.addHeapSnapshotChunk":
                    chunks.append(m["params"]["chunk"])
                elif m.get("id") == mid:
                    got = True
                    deadline = time.time() + 1  # brief drain for trailing chunks
        data = "".join(chunks)
        out = a.out or f"heap-{int(time.time())}.heapsnapshot"
        with open(out, "w") as f:
            f.write(data)
        def render():
            console.print(f"[green]saved[/green] {len(data):,} bytes → {esc(out)}")
            console.print("[dim]load in Chrome DevTools ▸ Memory ▸ Load profile[/dim]")

        return emit(a, {"ok": True, "out": os.path.abspath(out), "bytes": len(data)}, render)
    finally:
        c.close()


# ---- Higher-level: read / extract / links (data) and wait / fill-form (flows) ----
def cmd_links(a):
    pg, t = _dom_page(a)
    try:
        r = reading.links(pg, getattr(a, "frame", None))
    finally:
        _dom_close(pg)
    host, links = r.get("host", ""), r.get("links", [])

    def internal(u):
        try:
            return urlsplit(u).netloc in ("", host)
        except Exception:
            return False
    if a.internal:
        links = [l for l in links if internal(l["href"])]
    elif a.external:
        links = [l for l in links if not internal(l["href"])]
    if a.json:
        out_json(links)
        return
    tbl = Table(header_style="bold cyan", title=f"{len(links)} links")
    tbl.add_column("text", max_width=45); tbl.add_column("href", max_width=70)
    for l in links:
        tbl.add_row(esc(l["text"]) or "—", esc(l["href"]))
    console.print(tbl)


def _parse_field(spec):
    if "=" not in spec:
        raise CDPError(f"bad --field {spec!r} — use name=selector[@attr][]")
    name, sel = spec.split("=", 1)
    attr, allm = None, False
    if "@" in sel:
        sel, attr = sel.rsplit("@", 1)
    if sel.endswith("[]"):
        allm, sel = True, sel[:-2]
    return {"name": name.strip(), "sel": sel.strip(), "attr": attr, "all": allm}


def cmd_extract(a):
    specs = [_parse_field(s) for s in a.field]
    pg, t = _dom_page(a)
    try:
        try:
            r = reading.extract(pg, specs, getattr(a, "frame", None))
        except dom.JSError as e:
            raise UserError(f"extract failed: {str(e).splitlines()[0]}", "bad-args")
    finally:
        _dom_close(pg)
    out_json(r)          # extract is structured data → always JSON


def cmd_read(a):
    import html as htmllib
    import re
    from collections import Counter
    from readability import Document
    from markdownify import markdownify as mdify

    def to_md(fragment):
        text = mdify(fragment, heading_style="ATX").strip()
        return re.sub(r"\n{3,}", "\n\n", text)

    def plain(fragment):
        s = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1\s*>", " ", fragment)
        s = re.sub(r"(?s)<[^>]+>", " ", s)
        return re.sub(r"\s+", " ", htmllib.unescape(s)).strip()

    def words(s):
        return Counter(re.findall(r"[^\W_]+", s.casefold()))

    def article(part):
        html = part.get("html") or ""
        url = part.get("url") or ""
        doc = Document(html)
        title = doc.short_title()
        summary = doc.summary(html_partial=True)
        md = to_md(summary)
        if part.get("hasMain"):
            baseline = part.get("mainText") or ""
            fallback_html = part.get("mainHtml") or ""
            fallback_source = "main"
        else:
            baseline = part.get("cleanText") or ""
            fallback_html = part.get("bodyHtml") or html
            fallback_source = "page"
        page_text = (part.get("pageText") or "").strip()
        main_words = words(baseline)
        result_text = plain(summary)
        total = sum(main_words.values())
        kept = sum((main_words & words(result_text)).values())
        coverage = (kept / total) if total else (1.0 if result_text else 0.0)
        source, hint = "article", None
        if (total and coverage < 0.6) or (not md.strip() and page_text):
            source = fallback_source
            fallback_md = to_md(fallback_html)
            md = fallback_md if fallback_md.strip() else (page_text or md)
            if total and coverage < 0.6:
                pct = int(coverage * 100)
                hint = (f"readability kept only {pct}% of the main text; "
                        f"showing the {source} content instead.")
            else:
                hint = f"readability found no article text; showing the {source} content instead."
        return {"url": url, "title": title, "markdown": md, "source": source,
                "hint": hint, "pageText": page_text}

    def frame_size(frame):
        try:
            return frame._view()[4:]
        except Exception:
            return 0, 0

    pg, t = _dom_page(a)
    try:
        parts = reading.read_parts(pg, getattr(a, "frame", None))
        silent = pg.silent_frames(getattr(a, "frame", None))
        sized = [(f, p, *frame_size(f)) for f, p in parts]
    finally:
        _dom_close(pg)
    main_frame, main_part, _, _ = sized[0]
    extra = [(f, p, w, h) for f, p, w, h in sized[1:] if p]
    main_text = (main_part.get("pageText") or "").strip()
    chosen = None
    if extra and len(main_text) < 120:
        for f, p, w, h in extra:
            ft = (p.get("pageText") or "").strip()
            if len(ft) < 100 or len(ft) < len(main_text) * 2:
                continue
            if w < 300 or h < 200 or w * h < 100_000:
                continue
            if chosen is None or w * h > chosen[2]:
                chosen = (f, p, w * h)
    appended = []
    if chosen is not None:
        f, p, _ = chosen
        res = article(p)
        title = res["title"] or f.url()
        url = res["url"] or f.url()
        md = res["markdown"]
        source = "frame"
        hint = (f"the main page has little content of its own; "
                f"showing the large frame {url} instead.")
        if res["hint"]:
            hint += " " + res["hint"][0].upper() + res["hint"][1:]
    else:
        res = article(main_part)
        title, url, md, source, hint = (res["title"], res["url"], res["markdown"],
                                        res["source"], res["hint"])
        for f, p, _w, _h in extra:
            ft = (p.get("pageText") or "").strip()
            if len(ft) < 80:
                continue
            r = article(p)
            fmd = (r["markdown"] or "").strip() or ft
            furl = r["url"] or f.url()
            appended.append(f"## Frame: {furl}\n\n{fmd}")
        if appended:
            md = md.rstrip() + "\n\n" + "\n\n".join(appended)
    if silent:
        hint = " ".join(filter(None, [hint, "not included, the frame does not answer: "
                                      + ", ".join(silent[:5])]))
    payload = {"url": url, "title": title, "markdown": md, "chars": len(md), "source": source}
    if hint:
        payload["hint"] = hint
    if a.json:
        out_json(payload)
        return
    if a.out:
        with open(a.out, "w") as f:
            f.write(f"# {title}\n\n{md}\n")
        if hint:
            err.print(f"[dim]{esc(hint)}[/dim]")
        console.print(f"[green]wrote[/green] {len(md):,} chars → {esc(a.out)}")
        return
    if hint:
        err.print(f"[dim]{esc(hint)}[/dim]")
    from rich.markdown import Markdown
    console.print(f"[bold]{esc(title)}[/bold]  [dim]{esc(url)}[/dim]\n")
    console.print(Markdown(md[:a.max]))
    if len(md) > a.max:
        console.print(f"[dim]… truncated ({len(md):,} chars). Use --out to save all, or --json.[/dim]")


def cmd_wait(a):
    if a.frame and not (a.selector or a.text):
        raise UserError("--frame goes with --selector or --text", "bad-args")
    what = ""
    pg, t = _dom_page(a)
    _limit(pg.c, a.timeout)
    timeout_ms = a.timeout * 1000
    try:
        try:
            if a.selector:
                what = f"selector {a.selector!r}" + (" gone" if a.gone else "")
                dom.wait_selector(pg, a.selector, a.gone, timeout_ms, frame=getattr(a, "frame", None))
            elif a.text:
                what = f"text {a.text!r}" + (" gone" if a.gone else "")
                dom.wait_text(pg, a.text, a.gone, timeout_ms, frame=getattr(a, "frame", None))
            elif a.url:
                what = f"url ~ {a.url!r}"
                dom.wait_url(pg, a.url, timeout_ms)
            elif a.network_idle:
                what = "network idle"
                seeds = _read_net_file(t)
                pg.c.start_network(wait=True)
                if any("target" in e for e in seeds):
                    pg.c.wait_children()
                tr = pg.c.tracker
                tr.seed(seeds)
                deadline = pg.c.deadline or (time.time() + timeout_ms / 1000)
                remaining_ms = max(0.0, (deadline - TIMEOUT_MARGIN - time.time()) * 1000)
                dom.wait_network_idle(pg, remaining_ms,
                                      on_tick=lambda: _resource_check(pg.c, tr))
                _write_net_file(t, pg.c)
            else:
                raise UserError("specify --selector / --text / --url / --network-idle", "bad-args")
        except dom.DomError as e:
            if isinstance(e, dom.JSError):
                raise UserError(str(e), "bad-args")
            if a.network_idle:
                left = [e_["url"] for e_ in pg.c.tracker.seeded_entries()]
                note = ("; started by an earlier command, so its end may have been missed: "
                        + ", ".join(left[:5])) if left else ""
                raise UserError(str(e) + note, "timeout", **getattr(e, "extra", {}))
            base = f"timeout waiting for {what}"         # what the engine adds names a frame
            raise UserError(str(e) if str(e).startswith(base + ": ") else base, "timeout")
        url = pg.url()
    finally:
        pg.c.deadline = None
        _dom_close(pg)
    if a.json:
        out_json({"ok": True, "waited": what, "url": url})
    else:
        console.print(f"[green]ready[/green] {esc(what)}  [dim]({esc(url)})[/dim]")


def _split_set(spec):
    """`SELECTOR=VALUE` → (selector, value), at the first `=` that is not part of the
    selector itself: `input[name=pass]=x` is about `input[name=pass]`."""
    depth, quote, i = 0, "", 0
    while i < len(spec):
        ch = spec[i]
        if ch == "\\":
            i += 1                       # an escaped character is never syntax
        elif quote:
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        elif ch == "=" and depth <= 0 and spec[:i].strip():
            return spec[:i].strip(), spec[i + 1:]
        i += 1
    raise UserError(f"bad --set {spec!r} — use selector=value", "bad-args")


def cmd_fillform(a):
    fields = [_split_set(spec) for spec in a.set]
    results, submitted, url, failure = [], False, "", None

    def attempt(what, fn):
        """Run one step of the form; record how it went and remember the first failure."""
        nonlocal failure
        try:
            info = fn()
            return {**what, "ok": True, **(info if isinstance(info, dict) else {})}
        except dom.DomError as e:
            reason = f"{next(iter(what.values()))}: {e}"
            extra = dict(getattr(e, "extra", {}) or {})
            if failure is None:
                failure = UserError(reason, e.kind, **extra)
            return {**what, "ok": False,
                    "error": {"kind": e.kind, "message": str(e)}, **extra}

    pg, t = _dom_page(a)
    c = pg.c
    c.start_network()
    _limit(c, a.timeout)
    timeout_ms = a.timeout * 1000
    report, obs = {}, {"dialogs": [], "opened": [], "navigated": False}
    frame_sub = getattr(a, "frame", None)
    try:
        for sel, val in fields:
            results.append(attempt({"selector": sel},
                                   lambda: dom.fill(pg, dom.by_selector(pg, sel, frame=frame_sub), val,
                                                    timeout_ms)))
        # never submit a form we could not fill: a half-filled one may well be accepted
        if not failure and (a.submit or a.enter):
            sel = a.submit or fields[-1][0]
            loc = dom.by_selector(pg, sel, frame=frame_sub)
            act = dom.click if a.submit else dom.press_enter
            done = attempt({"submit": sel}, lambda: act(pg, loc, timeout_ms))
            # sent, but not answered: whether the form went out is not known
            submitted = None if done.get("delivered") else done["ok"]
            if not submitted:
                results.append(done)
        time.sleep(0.15)
        url = pg.url()
        report = {"fields": results, "submitted": submitted, "url": url}
        obs = _report(c, report)
    finally:
        _note_inflight(c, t)
        c.deadline = None
        _dom_close(pg)

    def render():
        for r in results:
            mark = "[green]✓[/green]" if r["ok"] else "[red]✗[/red]"
            console.print(f"{mark} {'' if 'selector' in r else 'submit '}"
                          f"{esc(r.get('selector') or r.get('submit'))}")
        if submitted:
            console.print(f"[green]submitted[/green] → {esc(url)}")
        _render_report(obs)

    if failure:
        if not a.json:
            render()
        note = "" if submitted is not False or not (a.submit or a.enter) else " (the form was not submitted)"
        raise UserError(f"{failure}{note}", failure.kind, **failure.extra, **report)
    return emit(a, {"ok": True, **report}, render)


# ---- Tier 3: performance (Core Web Vitals + trace) and Lighthouse ----
VITALS_JS = r"""(() => {
  const v = {lcp: null, cls: null, fcp: null, ttfb: null, inp: null};
  const obs = [];
  const watch = (type, fn, extra) => {
    try {
      if (PerformanceObserver.supportedEntryTypes &&
          !PerformanceObserver.supportedEntryTypes.includes(type)) return false;
    } catch (e) {}
    try {
      const o = new PerformanceObserver(list => {
        for (const e of list.getEntries()) { try { fn(e); } catch (err) {} }
      });
      o.observe(Object.assign({type: type, buffered: true}, extra || {}));
      obs.push(o);
      return true;
    } catch (e) { return false; }
  };
  watch('largest-contentful-paint', e => {
    v.lcp = e.renderTime || e.startTime;
  });
  let clsSessions = [];
  let clsMax = 0;
  const clsOk = watch('layout-shift', e => {
    if (e.hadRecentInput) return;
    const t = e.startTime, last = clsSessions[clsSessions.length - 1];
    if (last && t - last.last < 1000 && t - last.start < 5000) {
      last.value += e.value; last.last = t;
    } else {
      clsSessions.push({start: t, last: t, value: e.value});
    }
    const cur = clsSessions[clsSessions.length - 1];
    if (cur.value > clsMax) clsMax = cur.value;
    v.cls = clsMax;
  });
  if (clsOk) v.cls = 0;
  watch('paint', e => {
    if (e.name === 'first-contentful-paint') v.fcp = e.startTime;
  });
  watch('event', e => {
    if (v.inp === null || e.duration > v.inp) v.inp = e.duration;
  }, {durationThreshold: 16});
  window.__v = v;
  window.__vobs = obs;
  window.__vitals = () => {
    let ttfb = null;
    try {
      const n = performance.getEntriesByType('navigation')[0];
      if (n && typeof n.responseStart === 'number' && n.responseStart > 0) ttfb = n.responseStart;
    } catch (e) {}
    return {lcp: v.lcp, cls: v.cls, fcp: v.fcp, ttfb: ttfb, inp: v.inp,
            href: location.href, ready: document.readyState};
  };
})()"""

_VITALS_CLEANUP_JS = r"""(() => {
  try { if (window.__vobs) window.__vobs.forEach(o => o.disconnect()); } catch (e) {}
  try { delete window.__v; delete window.__vitals; delete window.__vobs; } catch (e) {}
})()"""

# The stealth bundle: patches the runtime JS fingerprints that only an automated /
# headless Chrome leaks, so ordinary sites don't switch behaviour on us. Registered
# via Page.addScriptToEvaluateOnNewDocument so it runs before the page's own scripts,
# in every frame. Every patch is guarded, idempotent and never throws.
#
# Two rules learned from probing real Chrome:
#   * Only patch what is actually wrong. Modern (new-headless) Chrome already ships
#     real plugins, window.chrome, languages and consistent permissions — patching
#     those anyway would REPLACE an authentic value with a detectable fake. Each
#     patch is guarded to fire only on the broken/headless signature.
#   * A patched native must still look native. Overriding a function changes its
#     .toString() to reveal our source, which is itself a tell — so we install a
#     toString mask and route every patched function through it.
#
# Deliberately does NOT touch the User-Agent (it stays honest, incl. the
# HeadlessChrome token). navigator.userAgentData brands are already clean. This
# defeats common fingerprint checks, not a determined adversary; CDP attachment
# itself still has side-channels.
STEALTH_JS = r"""(() => {
  // ---- make patched functions report [native code] via .toString() ----
  const origToString = Function.prototype.toString;
  const masks = new WeakMap();
  const nativeStr = (name) => 'function ' + name + '() { [native code] }';
  function toString() { return masks.has(this) ? masks.get(this) : origToString.call(this); }
  masks.set(toString, origToString.call(origToString));   // the mask must look native too
  try { Function.prototype.toString = toString; } catch (e) {}
  const mask = (fn, name) => { try { masks.set(fn, nativeStr(name)); } catch (e) {} return fn; };
  const def = (o, k, get) => {
    try { mask(get, 'get ' + k); Object.defineProperty(o, k, {get, configurable:true, enumerable:true}); } catch (e) {}
  };

  // navigator.webdriver: only when it is actually true (real automation). New
  // headless already reports false-on-prototype, which is what a normal browser
  // does — leave it, don't add a tell-tale own getter returning undefined.
  try { if (navigator.webdriver === true) def(Navigator.prototype, 'webdriver', () => false); } catch (e) {}

  // window.chrome: only if missing (old headless). New headless has the real one.
  try { if (!window.chrome) window.chrome = { runtime: {} }; } catch (e) {}

  // languages: only if empty (old headless reported []).
  try { if (!navigator.languages || !navigator.languages.length)
      def(navigator, 'languages', () => ['en-US', 'en']); } catch (e) {}

  // plugins/mimeTypes: only if empty. (A synthesized list is imperfect, but an
  // empty one is a certain tell; modern Chrome ships a real list so this no-ops.)
  try {
    if (!navigator.plugins || navigator.plugins.length === 0) {
      const data = [
        {name:'PDF Viewer', filename:'internal-pdf-viewer', desc:'Portable Document Format'},
        {name:'Chrome PDF Viewer', filename:'internal-pdf-viewer', desc:'Portable Document Format'},
        {name:'Chromium PDF Viewer', filename:'internal-pdf-viewer', desc:'Portable Document Format'},
      ];
      const mimes = [];
      const plugins = data.map(d => {
        const m = {type:'application/pdf', suffixes:'pdf', description:d.desc};
        const p = {name:d.name, filename:d.filename, description:d.desc, length:1, 0:m};
        m.enabledPlugin = p; mimes.push(m); return p;
      });
      def(navigator, 'plugins', () => plugins);
      def(navigator, 'mimeTypes', () => mimes);
    }
  } catch (e) {}

  // permissions.query: fix ONLY the classic headless mismatch (Notification.permission
  // === 'denied' while query would say 'prompt'). New headless is consistent, so skip.
  try {
    const q = navigator.permissions && navigator.permissions.query;
    if (q && typeof Notification !== 'undefined' && Notification.permission === 'denied') {
      const patched = function query(p) {
        return (p && p.name === 'notifications')
          ? Promise.resolve({state: Notification.permission, onchange: null})
          : q.call(navigator.permissions, p);
      };
      navigator.permissions.query = mask(patched, 'query');
    }
  } catch (e) {}

  // WebGL: only rewrite the UNMASKED vendor/renderer when the GPU is software
  // (SwiftShader / llvmpipe / ANGLE-Software) — never lie about a real GPU.
  try {
    const probe = document.createElement('canvas').getContext('webgl');
    const ext = probe && probe.getExtension('WEBGL_debug_renderer_info');
    const cur = ext ? String(probe.getParameter(ext.UNMASKED_RENDERER_WEBGL)) : '';
    if (/swiftshader|llvmpipe|software|subzero/i.test(cur)) {
      const patch = (proto) => {
        if (!proto) return;
        const orig = proto.getParameter;
        const patched = function getParameter(p) {
          if (p === 37445) return 'Intel Inc.';                 // UNMASKED_VENDOR_WEBGL
          if (p === 37446) return 'Intel Iris OpenGL Engine';   // UNMASKED_RENDERER_WEBGL
          return orig.call(this, p);
        };
        proto.getParameter = mask(patched, 'getParameter');
      };
      patch(window.WebGLRenderingContext && WebGLRenderingContext.prototype);
      patch(window.WebGL2RenderingContext && WebGL2RenderingContext.prototype);
    }
  } catch (e) {}

  // screen: headless reports 800x600 regardless of window size, which contradicts a
  // larger window. Only correct the tiny default; leave a real display alone.
  try {
    if (screen.width <= 800 && screen.height <= 600) {
      const w = Math.max(window.outerWidth || 0, window.innerWidth || 0, 1920);
      const h = Math.max(window.outerHeight || 0, window.innerHeight || 0, 1080);
      def(Screen.prototype, 'width', () => w);
      def(Screen.prototype, 'height', () => h);
      def(Screen.prototype, 'availWidth', () => w);
      def(Screen.prototype, 'availHeight', () => h);
    }
  } catch (e) {}
})()"""

# metric -> (good_max, needs_max, unit) per web.dev thresholds
VITAL_THRESH = {
    "LCP": (2500, 4000, "ms"), "CLS": (0.1, 0.25, ""), "INP": (200, 500, "ms"),
    "FCP": (1800, 3000, "ms"), "TTFB": (800, 1800, "ms"),
}


def _scratch_target(a, hint):
    """A blank tab to work in, or the browser's own refusal plus the way around it.

    Opening a scratch tab is how the URL form of perf/capture/seo works. A browser
    with no tab model can't, and the useful thing to say then is not "it failed"
    but which flag reaches a window that is already open.
    """
    try:
        return new_target(a.host, a.port, "about:blank")
    except UserError as e:
        raise UserError(f"{e} {hint}", e.kind) from None


def _rate(metric, val):
    if val is None:
        return "dim", "not-measured"
    good, needs, _ = VITAL_THRESH[metric]
    if val <= good:
        return "green", "good"
    if val <= needs:
        return "yellow", "needs-improvement"
    return "red", "poor"


def cmd_perf(a):
    if a.attach:
        c, t = connect(a.host, a.port, a.attach)
    else:
        t = _scratch_target(a, "— use `--attach TARGET` to measure one.")
        c = CDP(_target_ws(t))
    trace_events = []
    do_trace = bool(a.out)
    after_fact = bool(a.attach and not a.reload)
    script_id = None
    loaded = False
    note = None
    try:
        c.call("Page.enable")
        if do_trace:
            c.call("Tracing.start", {"transferMode": "ReportEvents",
                                     "traceConfig": {"recordMode": "recordUntilFull"}})
        if after_fact:
            # The collector was not there for the load: run it now against Chrome's
            # buffered observers, gather what it still has, then clean up below.
            c.call("Runtime.evaluate", {"expression": VITALS_JS, "returnByValue": True})
            url = t.get("url")
            time.sleep(max(a.wait, 0.05))
        else:
            # register the vitals collector so it runs before the page's own scripts
            added = c.call("Page.addScriptToEvaluateOnNewDocument", {"source": VITALS_JS})
            script_id = added.get("identifier")
            url = a.attach and t.get("url") or a.url
            if not a.attach:
                nav = c.call("Page.navigate", {"url": a.url})
                if nav.get("errorText"):
                    raise UserError(f"page did not load: {nav['errorText']}",
                                    "navigation-failed")
            elif a.reload:
                c.call("Page.reload")

            deadline = time.time() + 20
            with console.status("[cyan]measuring…[/cyan]"):
                for m in session.events(c, deadline):
                    if m is not None and m.get("method") == "Page.loadEventFired":
                        loaded = True
                        break
                time.sleep(a.wait)   # let LCP/CLS settle

        v = c.call("Runtime.evaluate",
                   {"expression": "window.__vitals ? window.__vitals() : null",
                    "returnByValue": True})["result"].get("value") or {}
        href = v.pop("href", "")
        ready = v.pop("ready", None)
        if after_fact:
            loaded = ready == "complete"
        if isinstance(href, str) and href.startswith("chrome-error://"):
            attempted = href
            try:
                hist = c.call("Page.getNavigationHistory")
                entries = hist.get("entries", [])
                idx = hist.get("currentIndex", -1)
                if 0 <= idx < len(entries):
                    attempted = entries[idx].get("url") or href
            except Exception:
                pass
            raise UserError(f"page did not load: {attempted}", "navigation-failed")

        if do_trace:
            mid = c.send("Tracing.end")
            done_at = None
            end = time.time() + 30
            for m in session.events(c, end):
                if m is None:
                    if done_at is not None and time.time() - done_at >= 0.5:
                        break
                    continue
                if m.get("method") == "Tracing.dataCollected":
                    trace_events.extend(m["params"].get("value", []))
                elif m.get("method") == "Tracing.tracingComplete":
                    done_at = time.time()
                elif m.get("id") == mid:
                    pass
                if done_at is not None and time.time() - done_at >= 0.5:
                    break
    finally:
        if script_id:
            try:
                c.call("Page.removeScriptToEvaluateOnNewDocument",
                       {"identifier": script_id}, timeout=2)
            except Exception:
                pass
        if a.attach:
            try:
                c.call("Runtime.evaluate", {"expression": _VITALS_CLEANUP_JS}, timeout=2)
            except Exception:
                pass
        if not a.attach:
            close_target(a.host, a.port, t["id"])
        c.close()

    values = [("LCP", v.get("lcp")), ("CLS", v.get("cls")), ("INP", v.get("inp")),
              ("FCP", v.get("fcp")), ("TTFB", v.get("ttfb"))]
    if values[-1][1] is not None and values[-1][1] <= 0:
        values[-1] = ("TTFB", None)
    if after_fact:
        missing = [m for m, val in values if val is None]
        note = "attached without reload: read Chrome's buffered performance entries"
        if missing:
            note += f"; not measured after the fact: {', '.join(missing)}"
    if do_trace:
        with open(a.out, "w") as f:
            json.dump({"traceEvents": trace_events}, f)

    def render():
        console.print(Rule(f"[bold]Core Web Vitals[/bold] · {esc(url)}"))
        tbl = Table(header_style="bold cyan")
        tbl.add_column("metric"); tbl.add_column("value", justify="right"); tbl.add_column("rating")
        for metric, val in values:
            unit = VITAL_THRESH[metric][2]
            if val is None:
                tbl.add_row(metric, "not measured", "[dim]not-measured[/dim]")
            else:
                color, label = _rate(metric, val)
                shown = f"{val:.3f}" if metric == "CLS" else f"{val:.0f}{unit}"
                tbl.add_row(metric, shown, f"[{color}]{label}[/{color}]")
        console.print(tbl)
        if note:
            console.print(f"[dim]{esc(note)}[/dim]")
        if do_trace:
            console.print(f"[green]trace[/green] ({len(trace_events):,} events) → {esc(a.out)}  "
                          f"[dim](DevTools ▸ Performance ▸ Load profile)[/dim]")

    return emit(a, {"ok": True, "url": url, "loaded": loaded, "note": note,
                    "metrics": {m: {"value": val, "unit": VITAL_THRESH[m][2],
                                    "rating": _rate(m, val)[1]} for m, val in values},
                    "trace": os.path.abspath(a.out) if do_trace else None}, render)


def cmd_lighthouse(a):
    import shutil
    import subprocess
    lh = shutil.which("lighthouse")
    if not lh:
        nvm = os.path.expanduser("~/.nvm/versions/node")
        if os.path.isdir(nvm):
            for ver in sorted(os.listdir(nvm), reverse=True):
                cand = os.path.join(nvm, ver, "bin", "lighthouse")
                if os.path.exists(cand):
                    lh = cand
                    break
    if not lh:
        raise UserError("lighthouse CLI not found. Install it with:  npm i -g lighthouse", "missing-dep")

    cats = a.categories.split(",") if a.categories else None
    cmd = [lh, a.url, f"--port={a.port}", "--output=json", "--output-path=stdout",
           "--quiet", "--chrome-flags=--headless=new"]
    if cats:
        cmd.append("--only-categories=" + ",".join(cats))
    if a.preset == "desktop":
        cmd.append("--preset=desktop")
    node_bin = os.path.dirname(lh)
    env = dict(os.environ, PATH=node_bin + os.pathsep + os.environ.get("PATH", ""))
    with console.status("[cyan]running Lighthouse…[/cyan]"):
        p = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=180)
    if p.returncode != 0 or not p.stdout.strip():
        raise UserError(f"lighthouse failed: {p.stderr[-800:]}", "tool-failed")
    report = json.loads(p.stdout)
    if a.out:
        with open(a.out, "w") as f:
            f.write(p.stdout)

    url = report.get("finalUrl", a.url)
    scores = {key: {"title": cat.get("title", key),
                    "score": None if cat.get("score") is None else round(cat["score"] * 100)}
              for key, cat in report.get("categories", {}).items()}
    audits = report.get("audits", {})
    metrics = {label: audits[key]["displayValue"] for key, label in (
        ("first-contentful-paint", "FCP"), ("largest-contentful-paint", "LCP"),
        ("cumulative-layout-shift", "CLS"), ("total-blocking-time", "TBT"),
        ("speed-index", "Speed Index"), ("interactive", "TTI"))
        if (audits.get(key) or {}).get("displayValue")}

    def render():
        console.print(Rule(f"[bold]Lighthouse[/bold] · {esc(url)}"))
        tbl = Table(header_style="bold cyan")
        tbl.add_column("category"); tbl.add_column("score", justify="right")
        for cat in scores.values():
            pct = cat["score"]
            color = ("dim" if pct is None else "green" if pct >= 90 else "yellow" if pct >= 50 else "red")
            tbl.add_row(esc(cat["title"]), f"[{color}]{'n/a' if pct is None else pct}[/{color}]")
        console.print(tbl)
        mt = Table(header_style="bold cyan", title="key metrics")
        mt.add_column("metric"); mt.add_column("value", justify="right")
        for label, shown in metrics.items():
            mt.add_row(label, shown)
        console.print(mt)
        if a.out:
            console.print(f"[green]full report[/green] → {esc(a.out)}")

    return emit(a, {"ok": True, "url": url, "scores": {k: x["score"] for k, x in scores.items()},
                    "metrics": metrics, "out": os.path.abspath(a.out) if a.out else None}, render)


# ---- Tier 2: element interaction (native CDP engine, chromectl/dom.py) ----
SNAP_DIR = os.path.expanduser("~/.chromectl/snaps")
NET_DIR = os.path.expanduser("~/.chromectl/net")
NET_TTL = 60.0                                  # seeds older than this are ignored


def _snap_file(a, target_id):
    """Where `snapshot` parks its refs: per instance AND per tab, never in the CWD.

    One file per host-port let any other caller snapshotting the same browser (a
    monitor, a walk logger, a second agent) silently replace the refs an agent was
    holding, so its next `click --ref N` hit an element from someone else's snapshot.
    """
    os.makedirs(SNAP_DIR, exist_ok=True)
    inst = getattr(a, "instance", None) or f"{getattr(a, 'host', 'localhost')}-{getattr(a, 'port', 9222)}"
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in str(inst))
    return os.path.join(SNAP_DIR, f"{safe}-{target_id}.json")


def _dom_page(a):
    """Connect to the target and wrap it for the element engine. Returns (dom.Page, target)."""
    c, t = connect(a.host, a.port, a.target, timeout=getattr(a, "timeout", None))
    _apply_dialog_policy(c, a)
    return dom.Page(c), t


def _limit(c, seconds):
    """No call of this command waits longer than `seconds` after it began."""
    c.deadline = c.begun + seconds + TIMEOUT_MARGIN


def _acted(c):
    """The action is done: what is left is reporting it, which a spent --timeout must not
    turn into a failure."""
    c.deadline = max(c.deadline or 0, time.time() + 5)


def _dom_close(pg):
    try:
        pg.close()
    finally:
        pg.c.close()


def _net_file(target_id):
    """Where in-flight requests of a tab are remembered for `wait --network-idle`."""
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in str(target_id))
    return os.path.join(NET_DIR, f"{safe}.json")


def _write_net_file(t, c):
    ents = c.tracker.entries()
    path = _net_file(t["id"])
    if not ents:
        with contextlib.suppress(OSError):
            os.unlink(path)
        return
    try:
        os.makedirs(NET_DIR, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"entries": ents}, f)
        os.chmod(path, 0o600)
    except OSError:
        pass


def _read_net_file(t):
    try:
        with open(_net_file(t["id"])) as f:
            data = json.load(f)
    except (OSError, ValueError, TypeError):
        return []
    entries = data.get("entries") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        return []
    now = time.time()
    out = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        rid, url, ts = e.get("requestId"), e.get("url"), e.get("time")
        if not isinstance(rid, str) or not isinstance(url, str) or not url:
            continue
        if not isinstance(ts, (int, float)) or isinstance(ts, bool):
            continue
        ts = float(ts)
        if now - ts > NET_TTL or ts > now + 5:
            continue
        target, answered = e.get("target"), e.get("answered")
        out.append({"requestId": rid, "url": url, "type": str(e.get("type") or ""), "time": ts,
                    **({"target": target} if isinstance(target, str) else {}),
                    **({"answered": answered} if type(answered) in (int, float) else {})})
    return out


def _note_inflight(c, t):
    """Remember what is still in flight when an acting command ends (D4).

    Nobody can tell later whether a fetch() ended when the page does not read its body, so
    give one that was just sent a moment to be answered while we are here to see it."""
    if not getattr(c, "_pooled", False):
        end = time.time() + 0.3
        while c.tracker.unanswered_fetches() and time.time() < end:
            time.sleep(0.01)
    _write_net_file(t, c)


# Resource timing is kept per document, so ask every frame this one can reach. A frame in
# another process, or a worker, is asked in its own session.
RESOURCE_ENTRIES_JS = r"""(() => {
  const out = [];
  const visit = w => {
    let p;
    try { p = w.performance; p.timeOrigin; } catch (e) { return; }      // another origin
    const origin = p.timeOrigin / 1000;
    for (const e of p.getEntriesByType('resource'))
      if (e.responseEnd > 0) out.push([e.name, origin + e.startTime / 1000]);
    for (let i = 0; i < (w.length || 0); i++) visit(w[i]);
  };
  visit(globalThis);
  return [performance.timeOrigin / 1000, out];
})()"""


def _resource_check(c, tr):
    """Drop seeded in-flight entries that resource timing already reports as complete, and
    those of documents, frames and workers that are gone."""
    seeds = tr.seeded_entries()
    if not seeds:
        return
    origin, done = None, []
    targets = {info["targetId"]: sid for sid, info in list(c.children.items())}
    for target in {None, *(ent.get("target") for ent in seeds)}:
        if target is not None and target not in targets:
            continue
        try:
            r = c.call("Runtime.evaluate", {"expression": RESOURCE_ENTRIES_JS, "returnByValue": True},
                       session_id=targets.get(target), timeout=2)
            began, entries = r["result"]["value"]
        except (CDPError, CDPTimeout, KeyError, TypeError, ValueError):
            continue
        done += entries
        if target is None:
            origin = began
    for ent in seeds:
        old = origin is not None and ent["time"] < origin - 0.05
        gone = ent.get("target") and ent["target"] not in targets
        if old or gone or any(name == ent["url"] and start >= ent["time"] - 0.05 for name, start in done):
            tr.remove(ent["requestId"])


def _locate(pg, a, t):
    """Return (dom.Locator, refound) from --ref/--selector/--text/--role[--name]."""
    if getattr(a, "ref", None) is not None:
        snap = _snap_file(a, t["id"])
        if not os.path.exists(snap):
            raise UserError("no saved snapshot for this tab — run `chromectl snapshot` first",
                            "no-snapshot")
        data = json.load(open(snap))
        els = data.get("elements", [])
        if not (0 <= a.ref < len(els)):
            raise UserError(f"--ref {a.ref} out of range (0..{len(els)-1})", "bad-args")
        e = els[a.ref]
        now = pg.url()
        if data.get("url") and now and now != data["url"] and not getattr(a, "json", False):
            err.print(f"[yellow]warning:[/yellow] the page changed since the snapshot "
                      f"({esc(data['url'])} → {esc(now)})")
        frame = pg
        frame_url = e.get("frame") if isinstance(e.get("frame"), str) else None
        if e.get("frameId") or frame_url:
            frames = pg.frames(refresh=True)
            match = None
            if e.get("frameId"):
                match = next((f for f in frames if f.frame_id == e["frameId"]), None)
            if match is None and frame_url:
                match = next((f for f in frames if f.url() == frame_url), None)
            if match is None and frame_url:
                raise UserError(f"ref {a.ref} is in frame {frame_url}, which is gone — "
                                f"run `snapshot` again", "not-found")
            if match is not None:
                frame = match
        try:
            return dom.ref_locator(frame, e, f"ref {a.ref} ({e['role']} {e['name']!r})")
        except dom.DomError as ex:
            raise UserError(str(ex), ex.kind)
    frame_sub = getattr(a, "frame", None)
    if getattr(a, "selector", None):
        return dom.by_selector(pg, a.selector, frame=frame_sub), False
    if getattr(a, "role", None):
        return dom.by_role(pg, a.role, getattr(a, "name", None),
                           exact=getattr(a, "exact", False), frame=frame_sub), False
    if getattr(a, "text", None):
        return dom.by_text(pg, a.text, exact=getattr(a, "exact", False),
                           frame=frame_sub), False
    raise UserError("specify a target element: --ref N | --selector CSS | --text STR | "
                    "--role ROLE [--name STR]", "bad-args")


def _parse_at(spec):
    parts = spec.split(",")
    if len(parts) != 2:
        raise UserError(f"bad --at {spec!r} — use X,Y in viewport CSS px", "bad-args")
    try:
        x, y = float(parts[0].strip()), float(parts[1].strip())
    except ValueError:
        raise UserError(f"bad --at {spec!r} — use X,Y in viewport CSS px", "bad-args") from None
    if not (math.isfinite(x) and math.isfinite(y)):
        raise UserError(f"bad --at {spec!r} — use X,Y in viewport CSS px", "bad-args")
    return x, y


def _parse_pair(spec, what, single_is_y=False):
    parts = str(spec).split(",")
    if len(parts) == 1 and single_is_y:
        parts = ["0", parts[0]]
    if len(parts) != 2:
        raise UserError(f"bad {what} {spec!r} — use DX,DY", "bad-args")
    try:
        x, y = float(parts[0].strip()), float(parts[1].strip())
    except ValueError:
        raise UserError(f"bad {what} {spec!r} — use DX,DY", "bad-args") from None
    if not (math.isfinite(x) and math.isfinite(y)):
        raise UserError(f"bad {what} {spec!r} — use DX,DY", "bad-args")
    return x, y


def _locate_opts(pg, t, a, *, ref=None, selector=None, text=None, role=None, name=None,
                 exact=False):
    ns = argparse.Namespace(
        ref=ref, selector=selector, text=text, role=role, name=name, exact=exact,
        frame=getattr(a, "frame", None),
        json=getattr(a, "json", False), instance=getattr(a, "instance", None),
        host=getattr(a, "host", None), port=getattr(a, "port", None))
    return _locate(pg, ns, t)


def _at_point(a):
    """Validate `--at X,Y` and that it was not mixed with another locator."""
    if getattr(a, "at", None) is None:
        return None
    for name in ("ref", "selector", "text", "role", "name"):
        if getattr(a, name, None) is not None:
            raise UserError(f"--at cannot be combined with --{name}", "bad-args")
    if getattr(a, "exact", False):
        raise UserError("--at cannot be combined with --exact", "bad-args")
    if a.frame:
        raise UserError("--at is a point of the whole page: leave --frame out", "bad-args")
    return _parse_at(a.at)


def _hit_text(hit):
    if not hit:
        return ""
    if hit.get("role"):
        return f"{hit['role']} {hit.get('name') or ''}".strip()
    return f"<{hit.get('tag', '')}> {hit.get('name') or ''}".strip()


def _print_matched(loc):
    if getattr(loc, "matches", 0) > 1:
        console.print(f"[yellow]{loc.matches} elements matched; acted on "
                      f"{esc(_hit_text(loc.hit))}[/yellow]")


def _act(verb, fn, loc):
    """Run an element action, turning engine errors into CLI errors."""
    try:
        return fn()
    except dom.JSError as e:
        raise UserError(f"{verb} failed on {loc.desc}: {e}", "bad-args")
    except dom.DomError as e:
        if e.kind == "timeout":
            raise UserError(f"{verb} timed out on {loc.desc} ({e})", "timeout",
                            **getattr(e, "extra", {}))
        raise UserError(str(e), e.kind, **getattr(e, "extra", {}))


EMPTY_SNAPSHOT_HINT = ("0 interactive elements; if the page is still loading run "
                       "`chromectl wait --network-idle`; if it uses custom widgets try `chromectl a11y`")


def _state_label(st, covered=False):
    """`[collapsed]`, `[checked]`, `level 2` … for the snapshot table."""
    bits = ["covered"] if covered else []
    if "expanded" in st:
        bits.append("expanded" if st["expanded"] else "collapsed")
    for k in ("checked", "selected", "pressed"):
        v = st.get(k)
        if v is True:
            bits.append(k)
        elif v == "mixed":
            bits.append(f"{k}=mixed")
    if st.get("disabled"):
        bits.append("disabled")
    if "level" in st:
        bits.append(f"level {st['level']}")
    return ("[" + ", ".join(bits) + "]") if bits else ""


def _snapshot_warnings(a, unreadable):
    """Say what a snapshot left out, and what to run instead."""
    import shlex
    out = []
    frames = ({t["id"]: t for t in list_targets(a.host, a.port)}
              if any(u["kind"] == "frame" for u in unreadable) else {})
    for u in unreadable:
        if u["kind"] == "virtual-grid":
            target = f"{shlex.quote(a.target)} " if a.target else ""
            out.append({**u, "message": f"a grid shows {u['rows']} of about {u['approxTotal']} rows; to reach another "
                                        f"one: `scroll {target}--selector {shlex.quote(u['selector'])} --until-text TEXT`"})
            continue
        size = f"{u['width']}x{u['height']}"
        if u["kind"] == "canvas":
            out.append({"kind": "canvas", "message": f"canvas {size} not readable, use `screenshot`"})
            continue
        target = frames.get(u["frameId"])
        w = {"kind": "frame", "url": target["url"] if target else u["url"]}
        w["message"] = f"iframe {size} not included ({w['url'][:80] or 'no url'})"
        if target:
            w["target"] = target["id"]
            w["message"] += f", use `snapshot {target['id']}`"
        out.append(w)
    return out


def cmd_snapshot(a):
    pg, t = _dom_page(a)
    try:
        try:
            els, total, unreadable = dom.snapshot(pg, a.max, frame_sub=getattr(a, "frame", None))
        except dom.DomError as e:
            raise UserError(str(e), e.kind)
        url = pg.url() or t.get("url", "")
    finally:
        _dom_close(pg)
    warnings = _snapshot_warnings(a, unreadable)
    out = None
    if not a.no_save:
        out = a.out or _snap_file(a, t["id"])
        with open(out, "w") as f:
            json.dump({"url": url, "ts": time.time(), "targetId": t["id"], "elements": els}, f, indent=2)

    def render():
        tbl = Table(title=f"interactive elements · {esc(url[:60])}", header_style="bold cyan")
        tbl.add_column("#", justify="right"); tbl.add_column("role")
        tbl.add_column("name", max_width=44); tbl.add_column("state", style="yellow")
        tbl.add_column("selector", max_width=34, style="dim")
        for e in els:
            tbl.add_row(str(e["ref"]), esc(e["role"]), esc(e["name"]) or "—", esc(_state_label(e["states"], e.get("covered"))),
                        esc(e["selector"]))
        console.print(tbl)
        for w in warnings:
            console.print(f"[yellow]warning:[/yellow] {esc(w['message'])}", soft_wrap=True)
        where = f"refs saved to {out}" if out else "refs not saved (--no-save)"
        if not els:
            console.print(f"[dim]{EMPTY_SNAPSHOT_HINT}[/dim]")
            return
        tgt = f"{a.target} " if a.target else ""
        named = next((e for e in els if e["role"] != dom.CLICKABLE and e["name"]), None)
        alt = (f" or `chromectl click {tgt}--role {esc(named['role'])} --name \"{esc(named['name'])}\"`"
               if named else "")
        count = f"{len(els)} of {total} elements (--max 0 for all)" if total > len(els) else f"{total} elements"
        console.print(f"[dim]{count} → {esc(where)}. "
                      f"Act with `chromectl click {esc(tgt)}--ref {(named or els[0])['ref']}`{alt}[/dim]")

    payload = {"ok": True, "url": url, "count": len(els), "total": total, "truncated": total > len(els),
               "warnings": warnings, "refs": out, "elements": els}
    if not els:
        payload["hint"] = EMPTY_SNAPSHOT_HINT
    return emit(a, payload, render)


def _mouse_modifiers(a):
    try:
        return dom.modifier_mask(getattr(a, "modifiers", None))
    except dom.DomError as e:
        raise UserError(str(e), e.kind) from None


def _pointer_cmd(a, verb, past, key, loc_fn, at_fn):
    pg, t = _dom_page(a)
    c = pg.c
    c.start_network()
    _limit(c, a.timeout)
    try:
        mods = _mouse_modifiers(a)
        at = _at_point(a)
        if at is not None:
            x, y = at
            try:
                hit = dom.hit_at(pg, x, y)
                at_fn(pg, x, y, mods)
            except dom.DomError as e:
                raise UserError(str(e), e.kind, **e.extra) from None
            time.sleep(0.15)
            url = pg.url()

            def render_at():
                console.print(f"[green]{past}[/green] {x:g},{y:g} "
                              f"{esc(_hit_text(hit))}")
                console.print(f"[dim]url now: {esc(url)}[/dim]")
                _render_report(obs, obs["navigated"])

            out = {"ok": True, key: f"{x:g},{y:g}", "at": {"x": x, "y": y},
                   "matched": 1, "hit": hit, "url": url}
            obs = _report(c, out, navigated=True, wait_open=2.0)
            return emit(a, out, render_at)
        loc, refound = _locate(pg, a, t)
        _act(verb, lambda: loc_fn(pg, loc, a.timeout * 1000, mods), loc)
        _acted(c)
        time.sleep(0.15)
        url = pg.url()
        out = {"ok": True, key: loc.desc, "matched": loc.matches, "hit": loc.hit, "url": url}
        if refound or loc.refound:
            out["refound"] = True
        obs = _report(c, out, navigated=True, wait_open=2.0)

        def render():
            console.print(f"[green]{past}[/green] {esc(loc.desc)}")
            _print_matched(loc)
            console.print(f"[dim]url now: {esc(url)}[/dim]")
            _render_report(obs, obs["navigated"])

        return emit(a, out, render)
    finally:
        _note_inflight(c, t)
        c.deadline = None
        _dom_close(pg)


def cmd_click(a):
    return _pointer_cmd(a, "click", "clicked", "clicked", dom.click, dom.click_at)


def cmd_dblclick(a):
    return _pointer_cmd(a, "double-click", "double-clicked", "dblclicked",
                        dom.double_click, dom.double_click_at)


def cmd_rightclick(a):
    return _pointer_cmd(a, "right-click", "right-clicked", "rightclicked",
                        dom.right_click, dom.right_click_at)


def cmd_fill(a):
    value = " ".join(a.value)
    pg, t = _dom_page(a)
    c = pg.c
    c.start_network()
    _limit(c, a.timeout)
    try:
        loc, refound = _locate(pg, a, t)
        info = _act("fill", lambda: dom.fill(pg, loc, value, a.timeout * 1000), loc) or {}
        if a.enter:
            _act("press Enter", lambda: dom.press_enter(pg, loc, a.timeout * 1000), loc)
        _acted(c)
        url = pg.url()
        out = {"ok": True, "filled": loc.desc, "value": value, "enter": bool(a.enter),
               "matched": loc.matches, "hit": loc.hit, "url": url,
               "verified": bool(info.get("verified"))}
        if "actual" in info:
            out["actual"] = info["actual"]
        if refound or loc.refound:
            out["refound"] = True
        obs = _report(c, out)

        def render():
            shown = f"<{len(value)} characters>" if info.get("password") else repr(value)
            console.print(f"[green]filled[/green] {esc(loc.desc)} = {esc(shown)}"
                          + (" + Enter" if a.enter else ""))
            _print_matched(loc)
            if info.get("verified") is False:
                console.print("[yellow]note:[/yellow] could not read the value back; "
                              "the effect is unverified")
            _render_report(obs)
        return emit(a, out, render)
    finally:
        _note_inflight(c, t)
        c.deadline = None
        _dom_close(pg)


def cmd_expand(a):
    segments = [x.strip() for x in a.path.split(">") if x.strip()]
    if not segments:
        raise UserError('give a path like --path "Admin > Workflow > Approvals"', "bad-args")
    pg, t = _dom_page(a)
    c = pg.c
    _limit(c, a.timeout * len(segments))       # --timeout is per level
    try:
        try:
            steps = dom.expand_path(pg, segments, a.timeout * 1000, frame=getattr(a, "frame", None))
        except dom.DomError as e:
            raise UserError(str(e), e.kind, **e.extra)
        time.sleep(0.15)
        url = pg.url()
        out = {"ok": True, "steps": steps, "url": url}
        obs = _report(c, out)

        def render():
            for s_ in steps:
                via = f" via {s_['via']}" if s_.get("via") else ""
                console.print(f"[green]{s_['action']}[/green] {esc(s_['role'])} "
                              f"{esc(repr(s_['name']))}{via}")
            console.print(f"[dim]url now: {esc(url)}[/dim]")
            _render_report(obs)

        return emit(a, out, render)
    finally:
        c.deadline = None
        _dom_close(pg)


def cmd_hover(a):
    pg, t = _dom_page(a)
    c = pg.c
    _limit(c, a.timeout)
    try:
        at = _at_point(a)
        if at is not None:
            x, y = at
            try:
                hit = dom.hit_at(pg, x, y)
                dom.hover_at(pg, x, y)
            except dom.DomError as e:
                raise UserError(str(e), e.kind) from None
            url = pg.url()

            def render_at():
                console.print(f"[green]hovered[/green] {x:g},{y:g} {esc(_hit_text(hit))}")
                _render_report(obs)

            out = {"ok": True, "hovered": f"{x:g},{y:g}", "at": {"x": x, "y": y},
                   "matched": 1, "hit": hit, "url": url}
            obs = _report(c, out)
            return emit(a, out, render_at)
        loc, refound = _locate(pg, a, t)
        _act("hover", lambda: dom.hover(pg, loc, a.timeout * 1000), loc)
        url = pg.url()
        out = {"ok": True, "hovered": loc.desc, "matched": loc.matches, "hit": loc.hit, "url": url}
        if refound or loc.refound:
            out["refound"] = True
        obs = _report(c, out)

        def render():
            console.print(f"[green]hovered[/green] {esc(loc.desc)}")
            _print_matched(loc)
            _render_report(obs)

        return emit(a, out, render)
    finally:
        c.deadline = None
        _dom_close(pg)


def cmd_scroll(a):
    has_loc = any(getattr(a, k, None) is not None
                  for k in ("ref", "selector", "text", "role", "name"))
    if a.into and not has_loc:
        raise UserError("--into needs a locator (--selector/--text/--role/--ref)", "bad-args")
    if a.into and (a.by is not None or a.to is not None or a.until_text is not None):
        raise UserError("--into cannot be combined with --by, --to or --until-text", "bad-args")
    if a.by is not None and a.to is not None:
        raise UserError("--by and --to cannot be combined", "bad-args")
    if a.until_text is not None and (a.by is not None or a.to is not None):
        raise UserError("--until-text cannot be combined with --by or --to", "bad-args")
    by = _parse_pair(a.by, "--by", single_is_y=True) if a.by is not None else None
    pg, t = _dom_page(a)
    c = pg.c
    _limit(c, a.timeout)
    try:
        loc = _locate(pg, a, t)[0] if has_loc else None
        if loc is None and a.frame:
            loc = dom.by_selector(pg, ":root", frame=a.frame)
        try:
            if a.into:
                info = dom.scroll_into(pg, loc, a.timeout * 1000)
            elif a.until_text is not None:
                info = dom.scroll_until_text(pg, loc, a.until_text, a.timeout * 1000)
            elif a.to is not None:
                info = dom.scroll_to(pg, loc, a.to, a.timeout * 1000)
            else:
                if by is None:
                    info = dom.scroll_default(pg, loc, a.timeout * 1000)
                else:
                    info = dom.scroll_by(pg, loc, by[0], by[1], a.timeout * 1000)
        except dom.DomError as e:
            raise UserError(str(e), e.kind, **getattr(e, "extra", {})) from None
        _acted(c)
        out = {"ok": True, **info}
        if loc is not None:
            out.setdefault("matched", loc.matches)
            out.setdefault("hit", loc.hit)
        obs = _report(c, out)

        def render():
            if out["scrolled"]["x"] == 0 and out["scrolled"]["y"] == 0:
                console.print(f"[yellow]nothing moved[/yellow] ({esc(info['element'])})")
            else:
                console.print(f"[green]scrolled[/green] {esc(info['element'])} "
                              f"x={out['scrolled']['x']:g} y={out['scrolled']['y']:g}")
            console.print(f"[dim]position x={out['position']['x']:g} "
                          f"y={out['position']['y']:g} atEnd={out['atEnd']}[/dim]")
            if info.get("untilText") is not None:
                console.print(f"[dim]found {esc(repr(info['untilText']))}[/dim]")
            _render_report(obs)

        return emit(a, out, render)
    finally:
        c.deadline = None
        _dom_close(pg)


def cmd_drag(a):
    src_at = _parse_at(a.at) if a.at is not None else None
    if src_at is not None:
        for name in ("ref", "selector", "text", "role", "name"):
            if getattr(a, name, None) is not None:
                raise UserError(f"--at cannot be combined with --{name}", "bad-args")
        if getattr(a, "exact", False):
            raise UserError("--at cannot be combined with --exact", "bad-args")
    src_has_loc = any(getattr(a, k, None) is not None
                      for k in ("ref", "selector", "text", "role", "name"))
    if src_at is None and not src_has_loc:
        raise UserError("give a drag source: --selector/--text/--role/--ref or --at X,Y",
                        "bad-args")
    has_dst_loc = any(getattr(a, k, None) is not None for k in
                      ("to_selector", "to_text", "to_ref", "to_role"))
    if a.to is not None and a.by is not None:
        raise UserError("--to and --by cannot be combined", "bad-args")
    if (a.to is not None or a.by is not None) and has_dst_loc:
        raise UserError("--to/--by cannot be combined with a --to-* locator", "bad-args")
    if a.to is None and a.by is None and not has_dst_loc:
        raise UserError("give a drag destination: --to X,Y | --by DX,DY | "
                        "--to-selector/--to-text/--to-role/--to-ref", "bad-args")
    if (a.to_name is not None or a.to_exact) and not has_dst_loc:
        raise UserError("--to-name/--to-exact need a destination locator option", "bad-args")
    dst_at = _parse_pair(a.to, "--to", single_is_y=False) if a.to is not None else None
    dst_by = _parse_pair(a.by, "--by", single_is_y=True) if a.by is not None else None
    pg, t = _dom_page(a)
    c = pg.c
    _limit(c, a.timeout)
    try:
        src_loc = _locate(pg, a, t)[0] if src_at is None else None
        dst_loc = None
        if has_dst_loc:
            dst_loc = _locate_opts(
                pg, t, a, ref=a.to_ref, selector=a.to_selector, text=a.to_text,
                role=a.to_role, name=a.to_name, exact=bool(a.to_exact))[0]
        try:
            res = dom.drag(pg, src_loc, src_at, dst_loc, dst_at, dst_by,
                           a.timeout * 1000, steps=a.steps)
        except dom.DomError as e:
            raise UserError(str(e), e.kind, **getattr(e, "extra", {})) from None
        _acted(c)
        out = {"ok": True, **res, "steps": int(a.steps)}
        if src_loc is not None:
            out["matched"] = src_loc.matches
            out["hit"] = src_loc.hit
            if src_loc.refound:
                out["refound"] = True
        if dst_loc is not None:
            out["toMatched"] = dst_loc.matches
            out["toHit"] = dst_loc.hit
        obs = _report(c, out)

        def render():
            kind = "native drag" if out["native"] else "pointer drag"
            src_text = _hit_text(out.get("hit")) or f"{out['from']['x']:g},{out['from']['y']:g}"
            console.print(f"[green]dragged[/green] {esc(src_text)} → "
                          f"{out['to']['x']:g},{out['to']['y']:g} ({kind})")
            _render_report(obs)

        return emit(a, out, render)
    finally:
        c.deadline = None
        _dom_close(pg)


# Commands whose optional tab is followed by free words. argparse can only hand the
# first word to `target`, so `fill --selector #q main page` would look for a tab "main".
WORD_ARGS = {"fill": "value", "type": "text", "press": "keys", "upload": "files",
             "eval": "js", "js": "js"}


def _command_index(tokens):
    """Where the subcommand sits in a step: after any global options such as `-i NAME`."""
    i = 0
    while i < len(tokens) and tokens[i].startswith("-"):
        i += 2 if tokens[i] in ("-i", "--instance", "--port", "--host") else 1
    return i


def _names_a_tab(host, port, word):
    """Is this word unmistakably a tab: 8 or more leading characters of an open tab's id?"""
    if len(word) < 8 or any(ch not in "0123456789ABCDEF" for ch in word):
        return False
    return any(t["id"].startswith(word) for t in list_targets(host, port))


def _parse_step(parser, line, run, current):
    """One `run` step → its parsed args, aimed at the right browser and the right tab.

    `current` maps (host, port) to that browser's current tab. The parser must default
    --host/--port to None, which is how a step that names its own browser is told apart
    from one that inherits the run's."""
    import shlex
    try:
        tokens = shlex.split(line)
    except ValueError as e:
        raise UserError(f"could not parse {line!r}: {e}", "bad-args") from None
    where = _command_index(tokens)
    missing = None
    try:
        sa = parser.parse_args(_normalize_at(tokens))
    except UsageError as e:
        # maybe only a required target is missing — retry with a placeholder in its place
        missing = UserError(f"could not parse {line!r}: {e}", "bad-args")
        try:
            sa = parser.parse_args(_normalize_at(tokens[:where + 1] + [""] + tokens[where + 1:]))
            if sa.target != "":
                raise e
        except (UsageError, AttributeError):
            raise missing from None
    if sa.instance:
        inst = _find_instance(sa.instance)
        if not inst:
            raise UserError(f"no managed instance {sa.instance!r} (see: chromectl instances)",
                            "no-instance")
        sa.host, sa.port = inst.get("host", run.host), inst["port"]
    elif sa.host is None and sa.port is None:
        sa.host, sa.port, sa.instance = run.host, run.port, run.instance
    else:
        sa.host, sa.port = sa.host or run.host, sa.port or run.port
    tab = current.get((sa.host, sa.port), "")
    if missing and not tab:              # no tab to fill the gap with: never guess one
        raise missing
    words = WORD_ARGS.get(sa.cmd)
    if words and tab and sa.target and not getattr(sa, "file", None) \
            and not _names_a_tab(sa.host, sa.port, sa.target):
        setattr(sa, words, [sa.target] + list(getattr(sa, words)))
        sa.target = ""
    if hasattr(sa, "method") and sa.cmd in ("raw", "cmd"):
        _shift_raw(sa)
    if hasattr(sa, "target") and not sa.target:
        sa.target = tab
    return sa


def cmd_run(a):
    """Run a sequence of chromectl steps in ONE process over pooled connections.

    Steps come from --step (repeatable), a FILE, or stdin. One opened tab becomes
    the implicit target for later steps. State persists across steps. A step may name
    its own browser (`-i NAME …`, `--port N …`); each browser has its own current tab.

    With --json every step runs in its own --json mode and the whole batch comes
    back as one array, so a caller can read what each step actually returned
    rather than scraping a rendered transcript.
    """
    global _RUN_ACTIVE
    if a.step:
        raw = a.step
    else:
        src = sys.stdin if (not a.file or a.file == "-") else open(a.file)
        raw = list(src)
    steps = [s.strip() for s in raw if s.strip() and not s.strip().startswith("#")]
    if not steps:
        raise UserError("no steps given (use --step, a FILE, or stdin)", "bad-args")

    agent = getattr(a, "json", False)
    parser = build_parser()
    parser.set_defaults(host=None, port=None)
    _RUN_ACTIVE = True
    current = {(a.host, a.port): a.target or ""}
    results, failed = [], 0
    try:
        for i, line in enumerate(steps, 1):
            if not agent:
                console.print(Rule(f"[dim]step {i}/{len(steps)}[/dim] [cyan]{esc(line[:100])}[/cyan]",
                                   align="left"))
            buf = io.StringIO()
            try:
                sa = _parse_step(parser, line, a, current)
                for opt in ("on_dialog", "dialog_text"):
                    if hasattr(sa, opt) and getattr(sa, opt) is None:
                        setattr(sa, opt, getattr(a, opt, None))
                if agent and hasattr(sa, "json"):
                    sa.json = True               # every step speaks JSON inside a --json run
                # a step's own rendering is captured, never interleaved with the batch JSON
                with contextlib.redirect_stdout(buf) if agent else contextlib.nullcontext():
                    res = sa.fn(sa)
                if sa.fn is cmd_open and isinstance(res, dict):
                    # opened tab → implicit target
                    current[(sa.host, sa.port)] = res.get("id", current.get((sa.host, sa.port), ""))
                results.append({"step": i, "cmd": line, "ok": True,
                                "result": _step_payload(buf.getvalue(), res) if agent else None})
            except KeyboardInterrupt:
                raise
            except (Exception, SystemExit) as e:     # a step can fail; the batch must survive it
                if isinstance(e, SystemExit):        # a nested `run`, `--help`
                    if not e.code:
                        results.append({"step": i, "cmd": line, "ok": True,
                                        "result": _step_payload(buf.getvalue(), None)})
                        continue
                    e = UserError(f"exited with code {e.code}")
                results.append({"step": i, "cmd": line,
                                **_error_payload(_error_kind(e), _error_text(e),
                                                 getattr(e, "extra", None))})
                failed += 1
                if not agent:
                    err.print(esc(f"step {i} failed: {_error_text(e)}"))
                if not a.keep_going:
                    break
    finally:
        _RUN_ACTIVE = False
        _release_pool_locks()
        with _POOL_LOCK:
            conns = list(_RUN_POOL.values())
            _RUN_POOL.clear()
        for c in conns:
            c._pooled = False
            c.close()
    if agent:
        out_json({"ok": failed == 0, "steps": len(steps), "failed": failed,
                  "results": results})
    elif failed:
        console.print(f"[red]{failed} step(s) failed[/red]")
    else:
        console.print(f"[green]done[/green] · {len(steps)} steps")
    if failed:
        sys.exit(1)
    return results


def _step_payload(captured, returned):
    """Best-effort structured result for one step of a --json run."""
    text = captured.strip()
    if text:
        try:
            return json.loads(text)
        except ValueError:
            return {"output": text}
    if isinstance(returned, (dict, list, str, int, float, bool)) or returned is None:
        return returned
    return {"output": str(returned)}


def _shift_raw(a):
    """`raw Page.navigate '{…}'`: argparse gives the first of two words to `target`, but
    something shaped like Domain.method is the method, and what follows its params."""
    import re
    if a.params is None and re.fullmatch(r"[A-Z][A-Za-z]*\.[a-z][A-Za-z]*", a.target or "") \
            and a.method.lstrip().startswith("{"):
        a.target, a.method, a.params = "", a.target, a.method


def cmd_raw(a):
    _shift_raw(a)
    try:
        params = json.loads(a.params) if a.params else {}
    except json.JSONDecodeError as e:
        raise UserError(f"bad JSON params: {e}", "bad-args") from None
    c, t = connect(a.host, a.port, a.target, require_page=a.target != "browser")
    try:
        r = c.call(a.method, params)
        return emit(a, r, lambda: console.print(JSON(json.dumps(r)), soft_wrap=True))
    finally:
        c.close()


def cmd_repl(a):
    c, t = connect(a.host, a.port, a.target, require_page=(a.target != "browser"))
    console.print(Panel(
        "Interactive CDP. Type: [cyan]Domain.method[/cyan] [dim]{\"json\": \"params\"}[/dim]\n"
        "Commands: [cyan].targets  .help  .quit[/cyan]   (Ctrl-D to exit)",
        title=f"repl → {esc(t.get('url', t['id']))}", border_style="cyan"))
    try:
        while True:
            try:
                line = console.input("[bold green]cdp>[/bold green] ").strip()
            except (EOFError, KeyboardInterrupt):
                console.print()
                break
            if not line:
                continue
            if line in (".quit", ".q", ".exit"):
                break
            if line == ".targets":
                for tt in list_targets(a.host, a.port):
                    console.print(f"  [dim]{tt['id'][:16]}…[/dim] {tt['type']:12} {esc(tt.get('url','')[:60])}")
                continue
            if line == ".help":
                console.print("  <Domain.method> [params-json]  e.g.  Runtime.evaluate {\"expression\":\"1+1\",\"returnByValue\":true}")
                continue
            parts = line.split(None, 1)
            method = parts[0]
            try:
                params = json.loads(parts[1]) if len(parts) > 1 else {}
            except json.JSONDecodeError as e:
                err.print(f"bad JSON: {esc(e)}")
                continue
            try:
                r = c.call(method, params)
                console.print(JSON(json.dumps(r)))
            except (CDPError, TimeoutError, ConnectionError) as e:
                err.print(str(e))
    finally:
        c.close()


def cmd_proto(a):
    proto = get_protocol(a.host, a.port)["domains"]
    q = a.query

    def typ(x):
        if "$ref" in x:
            return x["$ref"]
        if x.get("type") == "array":
            it = x.get("items", {})
            return (it.get("$ref") or it.get("type", "?")) + "[]"
        return x.get("type", "?")

    def show_params(items, label):
        if not items:
            return
        console.print(f"  [bold]{label}:[/bold]")
        for p in items:
            opt = " [dim](optional)[/dim]" if p.get("optional") else ""
            console.print(f"    [cyan]{p['name']}[/cyan]: [yellow]{esc(typ(p))}[/yellow]{opt}")
            d = p.get("description", "").replace("\n", " ")
            if d:
                console.print(f"        [dim]{esc(d[:110])}[/dim]")

    if not q:  # list all domains
        rows = [{"domain": d["domain"], "commands": len(d.get("commands", [])),
                 "events": len(d.get("events", []))} for d in proto]

        def render():
            tbl = Table(title="CDP domains", header_style="bold cyan")
            tbl.add_column("domain"); tbl.add_column("cmds", justify="right")
            tbl.add_column("events", justify="right")
            for d in rows:
                tbl.add_row(d["domain"], str(d["commands"]), str(d["events"]))
            console.print(tbl)

        return emit(a, rows, render)
    domain, _, name = q.partition(".")
    d = next((x for x in proto if x["domain"] == domain), None)
    if not d:
        raise UserError(f"no domain {domain} (see: chromectl proto)", "not-found")
    if name:
        cmd = next((c for c in d.get("commands", []) if c["name"] == name), None)
        ev = next((e for e in d.get("events", []) if e["name"] == name), None)
        item, kind = (cmd, "COMMAND") if cmd else (ev, "EVENT")
        if not item:
            raise UserError(f"no command/event {q} (see: chromectl proto {domain})", "not-found")

        def render():
            console.print(f"[bold magenta]{esc(kind)}[/bold magenta] [bold]{esc(q)}[/bold]")
            if item.get("description"):
                console.print(f"  [dim]{esc(item['description'].replace(chr(10), ' ')[:200])}[/dim]")
            show_params(item.get("parameters"), "parameters")
            if kind == "COMMAND":
                show_params(item.get("returns"), "returns")

        return emit(a, {"domain": domain, "kind": kind.lower(), **item}, render)
    commands = [c["name"] for c in d.get("commands", [])]
    events = [e["name"] for e in d.get("events", [])]

    def render():
        console.print(f"[bold]DOMAIN {esc(q)}[/bold]")
        console.print("  [bold]commands:[/bold] " + esc(", ".join(commands)))
        console.print("  [bold]events:[/bold]   " + esc(", ".join(events)))

    return emit(a, {"domain": domain, "commands": commands, "events": events}, render)


# --------------------------------------------------------------------------
# network capture (the Burp-style workhorse)
# --------------------------------------------------------------------------
def _fmt_headers(h):
    return "\n".join(f"{k}: {v}" for k, v in (h or {}).items())


def _record_to_raw(r, bodycap):
    from urllib.parse import urlsplit as us
    req = r.get("req", {})
    u = us(req.get("url", "http://?"))
    reqH = r.get("reqRawHeaders") or req.get("headers") or {}
    path = (u.path or "/") + (("?" + u.query) if u.query else "")
    out = ["==================== REQUEST ===================="]
    out.append(f"{req.get('method','?')} {path} HTTP/2")
    out.append(f"Host: {u.netloc}")
    out.append(_fmt_headers({k: v for k, v in reqH.items() if k.lower() != "host"}))
    if req.get("postData"):
        out.append("\n" + req["postData"][:bodycap])
    resp = r.get("resp", {})
    respH = r.get("respRawHeaders") or resp.get("headers") or {}
    out.append("\n==================== RESPONSE ====================")
    out.append(f"HTTP/2 {r.get('statusCode') or resp.get('status','?')}")
    out.append(_fmt_headers(respH))
    out.append("--- body ---")
    if r.get("bodyErr"):
        out.append(f"[body unavailable: {r['bodyErr']}]")
    elif r.get("b64"):
        out.append(f"[binary body, ~{int(len(r.get('body',''))*3/4)} bytes, omitted]")
    elif r.get("body") is not None:
        body = r["body"]
        if "json" in (resp.get("mimeType", "")).lower():
            try:
                body = json.dumps(json.loads(body), indent=2)
            except Exception:
                pass
        trunc = len(body) > bodycap
        out.append(body[:bodycap] + (f"\n… [truncated, {len(body)} chars]" if trunc else ""))
    return "\n".join(out)


def _build_har(records, page_url):
    entries = []
    for r in records:
        req = r.get("req", {})
        resp = r.get("resp", {})
        reqH = r.get("reqRawHeaders") or req.get("headers") or {}
        respH = r.get("respRawHeaders") or resp.get("headers") or {}
        body = r.get("body")
        content = {"size": len(body) if body else 0,
                   "mimeType": resp.get("mimeType", "")}
        if body is not None:
            content["text"] = body
            if r.get("b64"):
                content["encoding"] = "base64"
        location = netlog._header(respH, "location") or netlog._header(resp.get("headers"), "location")
        entry = {
            "startedDateTime": r.get("wallTime", ""),
            "time": 0,
            "request": {
                "method": req.get("method", ""),
                "url": req.get("url", ""),
                "httpVersion": "HTTP/2",
                "headers": [{"name": k, "value": str(v)} for k, v in reqH.items()],
                "queryString": [], "cookies": [],
                "headersSize": -1,
                "bodySize": len(req.get("postData", "")) if req.get("postData") else 0,
                "postData": ({"mimeType": reqH.get("content-type", ""),
                              "text": req["postData"]} if req.get("postData") else None),
            },
            "response": {
                "status": r.get("statusCode") or resp.get("status", 0),
                "statusText": resp.get("statusText", ""),
                "httpVersion": "HTTP/2",
                "headers": [{"name": k, "value": str(v)} for k, v in respH.items()],
                "cookies": [], "content": content,
                "redirectURL": r.get("redirectURL") or location or "",
                "headersSize": -1, "bodySize": content["size"],
            },
            "cache": {},
            "timings": {"send": 0, "wait": 0, "receive": 0},
        }
        ws = r.get("wsMessages")
        if ws:
            first = min(m.get("time", 0) for m in ws)
            entry["_webSocketMessages"] = [
                {"type": m["type"], "time": round(m.get("time", 0) - first, 6),
                 "opcode": m.get("opcode", 1), "data": m.get("data", "")}
                for m in ws]
        entries.append(entry)
    return {"log": {"version": "1.2",
                    "creator": {"name": "cdp.py", "version": "1.0"},
                    "pages": [{"startedDateTime": "", "id": "page_1",
                               "title": page_url, "pageTimings": {}}],
                    "entries": entries}}


def _buffer_subscribe(a, d):
    """Live-stream the daemon's capture events. Runs as a client (connects to the
    daemon socket), so it never routes into the daemon. Without --json it prints
    events live as they arrive; with --json it collects for --max seconds and
    returns one array (the streaming convention shared with watch/console)."""
    if not d.is_running():
        raise UserError("no daemon running (chromectl daemon start), then "
                        "`chromectl --daemon buffer start TARGET`", "no-instance")
    agent = getattr(a, "json", False)
    events = []
    stop = "--max" if a.max else "Ctrl-C"
    try:
        for ev in d.subscribe(backlog=a.backlog, max_seconds=a.max):
            if ev.get("event") == "subscribed":
                if not agent:
                    tgt = ev.get("target") or "(no capture running)"
                    console.print(Panel(f"subscribed · {esc(tgt)}  —  {stop} to stop",
                                        border_style="cyan"))
                continue
            if agent:
                events.append(ev)
            else:
                tx = ev.get("tx", {})
                console.print(f"[green]{esc(tx.get('method','?'))}[/green] "
                              f"[bold]{esc(tx.get('status')) or '-'}[/bold] "
                              f"[dim]{esc(tx.get('type')) or ''}[/dim] {esc(tx.get('url','')[:90])}")
    except KeyboardInterrupt:
        pass
    if agent:
        out_json({"ok": True, "count": len(events), "events": events})
    return events


def cmd_buffer(a):
    from chromectl import daemon as d
    action = a.action or "list"
    if action == "subscribe":
        return _buffer_subscribe(a, d)        # a client-side live stream
    if not d._IN_DAEMON:
        raise UserError("the capture buffer lives in the daemon — start it "
                        "(chromectl daemon start) and route with --daemon", "bad-args")
    if action == "start":
        info = d.buffer_start(a.host, a.port, a.target, maxlen=a.maxlen)
        return emit(a, {"ok": True, **info},
                    lambda: console.print(f"[green]capturing[/green] {esc(info['target'])} "
                                          f"[dim](ring of {info['maxlen']})[/dim]"))
    if action == "stop":
        info = d.buffer_stop(a.host, a.port, a.target or None)
        return emit(a, {"ok": True, **info},
                    lambda: console.print(f"[green]stopped[/green] {esc(info.get('target')) or ''}"
                                          if info.get("stopped") else
                                          "[yellow]no capture running[/yellow]"))
    info = d.buffer_list(a.max or 50, host=a.host, port=a.port, target=a.target or None)

    def render():
        state = info.get("state")
        if (state in (None, "none") and not info["count"]) or (
                not info["running"] and not info["count"] and state == "stopped"):
            console.print("[yellow]no capture running[/yellow] "
                          "(chromectl --daemon buffer start TARGET)")
            return
        where = esc(info.get("target")) or ""
        if state == "closed":
            head = f"[bold]{info['count']}[/bold] buffered · {where} · [red]tab closed[/red]"
        elif state == "stopped":
            head = f"[bold]{info['count']}[/bold] buffered · {where} · [yellow]stopped[/yellow]"
        else:
            head = f"[bold]{info['count']}[/bold] buffered · {where} · [green]capturing[/green]"
        console.print(Rule(head))
        tbl = Table(header_style="bold cyan")
        for col in ("#", "method", "status", "type", "url"):
            tbl.add_column(col)
        for x in info["transactions"]:
            tbl.add_row(str(x["i"]), esc(x["method"]) or "?", str(x["status"] or "-"),
                        esc(x["type"]) or "", esc((x["url"] or "")[:80]))
        console.print(tbl)
    return emit(a, {"ok": True, **info}, render)


# `hook --wrap NAME` recipes: register a before-any-script patch that logs every
# call to a common API through console.log, so `chromectl console` tails it live.
WRAP_RECIPES = {
    "fetch": r"""(() => { const o = window.fetch; if (!o || o.__cxwrapped) return;
      const w = function (...a) { try { console.log('[hook:fetch]',
        (a[0] && a[0].url) || a[0], (a[1] && a[1].method) || 'GET'); } catch (e) {}
        return o.apply(this, a); };
      w.__cxwrapped = true; window.fetch = w; })()""",
    "xhr": r"""(() => { const o = XMLHttpRequest.prototype.open; if (!o || o.__cxwrapped) return;
      const w = function (m, u, ...r) { try { console.log('[hook:xhr]', m, u); } catch (e) {}
        return o.call(this, m, u, ...r); };
      w.__cxwrapped = true; XMLHttpRequest.prototype.open = w; })()""",
}


def _hook_source(a):
    """Resolve the script a `hook add` should register: --wrap, --file, or --source."""
    if getattr(a, "wrap", None):
        recipe = WRAP_RECIPES.get(a.wrap)
        if not recipe:
            raise UserError(f"unknown --wrap {a.wrap!r} (known: {', '.join(WRAP_RECIPES)})",
                            "bad-args")
        return recipe
    if getattr(a, "file", None):
        try:
            with open(a.file) as f:
                return f.read()
        except OSError as e:
            raise UserError(str(e), "not-found") from None
    if getattr(a, "source", None):
        return a.source
    raise UserError("hook add needs --source, --file, or --wrap", "bad-args")


def cmd_hook(a):
    """Register a script that runs before any page script, on every new document.

    The one primitive (Page.addScriptToEvaluateOnNewDocument) behind both the
    stealth patches and generic API hooking. Two homes:

    * local / inside `run` (no --daemon): applied to ONE tab over the current
      connection. It lives only as long as that connection, so it is useful inside
      a `run` (pooled) and ephemeral one-shot. Because it only affects a tab's
      FUTURE documents, register it on a tab you already have, then navigate — e.g.
      `run --step 'open about:blank' --step 'hook stealth' --step 'goto URL'`.
    * daemon-resident (--daemon): kept in a registry and re-applied to every current
      and future target via browser-level auto-attach, so it survives one-shot
      calls, navigations and new tabs.
    """
    from chromectl import daemon as d
    action = a.action or "list"
    if d._IN_DAEMON:
        return _hook_daemon(a, d, action)
    if action in ("add", "stealth"):
        source = STEALTH_JS if action == "stealth" else _hook_source(a)
        c, t = connect(a.host, a.port, a.target)
        try:
            c.call("Page.enable")
            r = c.call("Page.addScriptToEvaluateOnNewDocument", {"source": source})
            ident = r.get("identifier")
        finally:
            c.close()                    # a no-op while pooled inside `run`
        ephemeral = not _RUN_ACTIVE

        def render():
            console.print(f"[green]hook added[/green] "
                          f"{'(stealth) ' if action == 'stealth' else ''}[dim]{esc(ident)}[/dim]")
            if ephemeral:
                console.print("[yellow]note:[/yellow] this hook lives only for this "
                              "connection — register it inside `run`, or with `--daemon`, "
                              "to persist across navigations and tabs.")
            else:
                console.print("[dim]affects this tab's next navigation; open/goto after this "
                              "step, or reload.[/dim]")
        return emit(a, {"ok": True, "identifier": ident, "kind": action,
                        "ephemeral": ephemeral}, render)
    raise UserError(f"`hook {action}` needs the resident registry — start the daemon "
                    f"(chromectl daemon start) and route with --daemon", "bad-args")


def _hook_daemon(a, d, action):
    """The --daemon side of `hook`: a resident registry + browser-level auto-attach."""
    if action in ("add", "stealth"):
        source = STEALTH_JS if action == "stealth" else _hook_source(a)
        hid = "stealth" if action == "stealth" else getattr(a, "id", None)
        info = d.hook_add(a.host, a.port, source, hook_id=hid)
        return emit(a, {"ok": True, **info}, lambda: console.print(
            f"[green]hook registered[/green] [bold]{esc(info['id'])}[/bold] "
            f"[dim](applied to {info['sessions']} live target(s); auto-applies to new ones)[/dim]"))
    if action == "remove":
        if not getattr(a, "id", None):
            raise UserError("hook remove needs an ID (see: chromectl --daemon hook list)", "bad-args")
        info = d.hook_remove(a.host, a.port, a.id)
        return emit(a, {"ok": info["removed"], **info}, lambda: console.print(
            f"[green]removed[/green] {esc(a.id)}" if info["removed"]
            else f"[yellow]no such hook[/yellow] {esc(a.id)}"))
    if action == "clear":
        info = d.hook_clear(a.host, a.port)
        return emit(a, {"ok": True, **info},
                    lambda: console.print(f"[green]cleared[/green] {info['removed']} hook(s)"))
    info = d.hook_list(a.host, a.port)    # list

    def render():
        if not info["hooks"]:
            console.print("[yellow]no hooks registered[/yellow] "
                          "(chromectl --daemon hook stealth)")
            return
        tbl = Table(header_style="bold cyan")
        for col in ("id", "instance", "attached", "targets", "source"):
            tbl.add_column(col)
        for h in info["hooks"]:
            src = h["source"].replace("\n", " ")
            tbl.add_row(esc(h["id"]), esc(h.get("instance", "")),
                        "yes" if h.get("attached") else "no",
                        str(h["sessions"]),
                        (esc(src[:70]) + "…") if len(src) > 70 else esc(src))
        console.print(tbl)
    return emit(a, {"ok": True, **info}, render)


def cmd_daemon(a):
    from chromectl import daemon as d
    action = a.action or "status"
    if action == "start":
        if a.foreground:
            d.serve()                 # blocks until stopped
            return
        pid = d.spawn_background()
        return emit(a, {"ok": True, "started": True, "pid": pid, "socket": d.SOCK},
                    lambda: console.print(f"[green]daemon started[/green] pid {pid}  "
                                          f"[dim]{d.SOCK}[/dim]\n"
                                          f"route calls with [cyan]--daemon[/cyan] or "
                                          f"[cyan]CHROMECTL_DAEMON=1[/cyan]"))
    if action == "stop":
        stopped = d.stop()
        return emit(a, {"ok": stopped, "stopped": stopped},
                    lambda: console.print(f"[green]daemon stopped[/green]" if stopped
                                          else "[yellow]no daemon running[/yellow]"))
    st = d.status()                   # "status"
    if st.get("running"):             # a daemon keeps the code it was started with
        from chromectl import __version__
        st["outdated"] = st.get("version") != __version__

    def render():
        if not st.get("running"):
            return console.print("[yellow]down[/yellow]")
        console.print(f"[green]up[/green] pid {st['pid']}, {st['pooled']} warm connection(s), "
                      f"up {st['uptime']}s")
        if st["outdated"]:
            console.print(f"[yellow]it runs chromectl {st.get('version') or '(an older version)'}, "
                          f"{__version__} is installed[/yellow] — restart it: "
                          "chromectl daemon stop && chromectl daemon start")

    return emit(a, st, render)


def cmd_capture(a):
    if a.attach:
        c, t = connect(a.host, a.port, a.attach)
        page_url = t.get("url", "")
        if not a.json:
            console.print(f"[cyan]attached to[/cyan] {esc(page_url)}")
    else:
        t = _scratch_target(a, "— use `--attach TARGET` to capture one.")
        c = CDP(_target_ws(t))
        page_url = a.url

    body_reqs = {}          # getResponseBody call id -> record
    loaded = {"v": a.attach and not a.reload}   # attach w/o reload: don't wait for load
    fetch_bodies = not a.no_bodies
    activity = {"last": time.time()}

    def on_body(rec, sid):
        if not fetch_bodies:
            return
        bid = c.send("Network.getResponseBody", {"requestId": rec["requestId"]}, session_id=sid)
        body_reqs[bid] = rec

    log = netlog.RequestLog(on_body=on_body, main_frame_id=t.get("id"))

    def handle(m):
        if "__error__" in m:
            raise ConnectionError(m["__error__"])
        mid = m.get("id")
        if mid is not None:                     # a response (to a body fetch)
            rec = body_reqs.pop(mid, None)
            if rec is not None:
                if "result" in m:
                    rec["body"] = m["result"].get("body")
                    rec["b64"] = m["result"].get("base64Encoded", False)
                else:
                    rec["bodyErr"] = m.get("error", {}).get("message", "?")
            return
        log.feed(m)
        method = m.get("method") or ""
        if method == "Page.loadEventFired" and not m.get("sessionId"):
            loaded["v"] = True
        if not netlog.ignored_for_idle(m, log):
            activity["last"] = time.time()

    try:
        c.start_network(wait=True)
        c.call("Page.enable")
        if not a.attach:
            c.call("Page.navigate", {"url": a.url})
        elif a.reload:
            c.call("Page.reload")

        # drain events already buffered during the setup calls
        for m in session.events(c, time.time(), sessions=True):
            handle(m)

        start = time.time()
        with console.status("[cyan]capturing…[/cyan]") as status:
            while True:
                for m in session.events(c, time.time() + 0.3, sessions=True):
                    if m is None:
                        continue
                    handle(m)
                    status.update(f"[cyan]capturing… {len(log.records)} requests[/cyan]")
                elapsed = time.time() - start
                idle = time.time() - activity["last"]
                done = loaded["v"] and not body_reqs and idle > a.quiet and log.records
                if done or elapsed > a.max:
                    break
    finally:
        rows = log.all()
        if not a.attach:
            close_target(a.host, a.port, t["id"])
        c.close()

    # filter
    if a.type:
        tl = a.type.lower()
        rows = [r for r in rows if tl in (r.get("type", "") or "").lower()]

    # summary
    by_type, by_status = {}, {}
    for r in rows:
        by_type[r.get("type", "?")] = by_type.get(r.get("type", "?"), 0) + 1
        s = r.get("statusCode") or r.get("resp", {}).get("status", "-")
        by_status[s] = by_status.get(s, 0) + 1
    agent = getattr(a, "json", False)
    if not agent:
        console.print(Rule(f"[bold]{len(rows)} transactions[/bold] for {esc(page_url)}"))
        console.print("  by type:   " + esc("  ".join(f"{k}={v}" for k, v in by_type.items())))
        console.print("  by status: " + esc("  ".join(f"{k}={v}" for k, v in by_status.items())))
        # render to console
        for r in rows[:a.print]:
            req = r.get("req", {})
            console.print(Rule(f"[green]{esc(req.get('method','?'))}[/green] {esc(req.get('url','')[:80])}",
                               style="dim"))
            print(_record_to_raw(r, a.bodycap))

    # save raw
    if a.out:
        with open(a.out, "w") as f:
            f.write("\n\n".join(_record_to_raw(r, 10 ** 9) for r in rows))
        if not agent:
            console.print(f"[green]raw dump[/green] ({len(rows)}) → {esc(a.out)}")
    # save HAR
    if a.har:
        with open(a.har, "w") as f:
            json.dump(_build_har(rows, page_url), f, indent=2)
        if not agent:
            console.print(f"[green]HAR[/green] → {esc(a.har)}  "
                          f"(import into DevTools ▸ Network, or Burp)")
    if agent:
        # bodies are dropped here on purpose: --out/--har carry them, and a full
        # capture inlined into a tool result is nearly always too big to be useful
        txs = []
        for r in rows:
            tx = {"method": r.get("req", {}).get("method"),
                  "url": r.get("req", {}).get("url"),
                  "type": r.get("type"),
                  "status": r.get("statusCode") or r.get("resp", {}).get("status"),
                  "mime": r.get("resp", {}).get("mimeType"),
                  "bytes": len(r.get("body") or "")}
            if r.get("from"):
                tx["from"] = r["from"]
            if r.get("messages"):
                tx["messages"] = dict(r["messages"])
            if r.get("type") == "EventSource":
                tx["events"] = int(r.get("events") or 0)
            if r.get("redirectURL"):
                tx["redirectURL"] = r["redirectURL"]
            if r.get("bodyErr"):
                tx["error"] = r["bodyErr"]
            elif (fetch_bodies and r.get("type") == "Fetch" and r.get("resp") and "body" not in r
                  and not r.get("redirectURL")):
                tx["note"] = "no body: the page has not read it, and Chrome keeps none then"
            txs.append(tx)
        out_json({"ok": True, "url": page_url, "count": len(rows),
                  "by_type": by_type, "by_status": {str(k): v for k, v in by_status.items()},
                  "out": os.path.abspath(a.out) if a.out else None,
                  "har": os.path.abspath(a.har) if a.har else None,
                  "transactions": txs})
    return rows


# --------------------------------------------------------------------------
# replay — re-send a captured/imported request, tampered, through the live
# session (fetch engine) or out-of-band with full header control (raw engine).
# The security-testing workhorse: import a Burp/curl/HAR request, swap the
# identity with --as, and diff two identities with --vs to prove access control.
# --------------------------------------------------------------------------

# Headers a browser forbids scripts from setting on fetch(): if a replayed
# request carries one, the fetch engine drops it silently — we surface them as
# `dropped` so a tampered Host/Cookie is never lost without the tester knowing.
_FETCH_FORBIDDEN = {
    "accept-charset", "accept-encoding", "access-control-request-headers",
    "access-control-request-method", "connection", "content-length", "cookie",
    "cookie2", "date", "dnt", "expect", "host", "keep-alive", "origin",
    "referer", "te", "trailer", "transfer-encoding", "upgrade", "via",
}


def _read_source(spec):
    """Read a replay source file, or stdin when spec is '-'."""
    if spec == "-":
        return sys.stdin.read()
    if not os.path.exists(spec):
        raise UserError(f"no such file: {spec}", "not-found")
    with open(spec) as f:
        return f.read()


def _parse_raw_http(text, scheme="https"):
    """Parse a raw HTTP/1.1 request (Burp 'Copy to file' / Repeater save).

    Wire format: request line, headers, a blank line, then the body. Burp files
    carry no scheme, so it defaults to https (override with --scheme/--url).
    """
    text = text.replace("\r\n", "\n").lstrip("\n")
    head, _, body = text.partition("\n\n")
    lines = head.split("\n")
    if not lines or len(lines[0].split()) < 2:
        raise UserError("not a raw HTTP request (want 'METHOD /path HTTP/x')", "bad-args")
    method, path = lines[0].split()[0], lines[0].split()[1]
    headers = {}
    for l in lines[1:]:
        if ":" in l:
            k, v = l.split(":", 1)
            headers[k.strip()] = v.strip()
    if path.startswith("http://") or path.startswith("https://"):
        url = path
    else:
        host = next((v for k, v in headers.items() if k.lower() == "host"), None)
        if not host:
            raise UserError("raw request has no Host header and a relative path — "
                            "pass --url", "bad-args")
        url = f"{scheme}://{host}{path}"
    return {"method": method, "url": url, "headers": headers, "body": body or None}


def _parse_curl(text):
    """Parse a `curl` command string (e.g. DevTools/Burp 'Copy as cURL')."""
    import shlex
    toks = shlex.split(text.replace("\\\n", " "))
    if toks and toks[0] == "curl":
        toks = toks[1:]
    method, url, body, headers = None, None, None, {}
    i = 0
    while i < len(toks):
        t = toks[i]
        if t in ("-X", "--request"):
            i += 1; method = toks[i]
        elif t in ("-H", "--header"):
            i += 1
            if ":" in toks[i]:
                k, v = toks[i].split(":", 1); headers[k.strip()] = v.strip()
        elif t in ("-d", "--data", "--data-raw", "--data-binary", "--data-ascii"):
            i += 1; body = (body + "&" + toks[i]) if body else toks[i]
        elif t in ("-b", "--cookie"):
            i += 1; headers["Cookie"] = toks[i]
        elif t in ("-A", "--user-agent"):
            i += 1; headers["User-Agent"] = toks[i]
        elif t in ("-e", "--referer"):
            i += 1; headers["Referer"] = toks[i]
        elif t == "--url":
            i += 1; url = toks[i]
        elif not t.startswith("-"):
            url = t
        # bare flags (-s, -k, --compressed, -i, -L, …) are ignored
        i += 1
    if not url:
        raise UserError("no URL found in the curl command", "bad-args")
    if body and not method:
        method = "POST"
    return {"method": method or "GET", "url": url, "headers": headers, "body": body}


def _add_header(headers, name, value):
    """Add to a header dict, keeping repeated names as a list instead of dropping one."""
    for existing in headers:
        if existing.lower() == name.lower():
            cur = headers[existing]
            if isinstance(cur, list):
                cur.append(value)
            else:
                headers[existing] = [cur, value]
            return
    headers[name] = value


def _header_get(headers, name):
    for k, v in (headers or {}).items():
        if k.lower() == name.lower():
            return ", ".join(v) if isinstance(v, list) else v
    return None


def _charset_of(headers):
    import re
    ct = _header_get(headers, "content-type")
    if not ct:
        return None
    m = re.search(r'charset\s*=\s*"?([^";\s]+)"?', str(ct), re.I)
    return m.group(1) if m else None


def _parse_har_entry(text, index):
    try:
        har = json.loads(text)
    except json.JSONDecodeError as e:
        raise UserError(f"not valid HAR JSON: {e}", "bad-args")
    entries = har.get("log", {}).get("entries", [])
    if not entries:
        raise UserError("HAR has no entries", "not-found")
    if index >= len(entries):
        raise UserError(f"--index {index} out of range (HAR has {len(entries)} entries)",
                        "bad-args")
    e = entries[index]
    req = e.get("request", {})
    headers = {h["name"]: h["value"] for h in req.get("headers", [])
               if not h["name"].startswith(":")}       # drop HTTP/2 pseudo-headers
    body = (req.get("postData") or {}).get("text")
    baseline = None
    resp = e.get("response")
    if resp:
        rh = {}
        for h in resp.get("headers", []):
            if not h["name"].startswith(":"):
                _add_header(rh, h["name"], h["value"])
        content = resp.get("content") or {}
        btext = content.get("text", "")
        if content.get("encoding") == "base64" and btext:
            try:
                btext = base64.b64decode(btext)
            except Exception:
                pass                     # not actually base64: compare what is stored
        baseline = {"status": resp.get("status", 0), "headers": rh, "body": btext}
    return {"method": req.get("method", "GET"), "url": req.get("url", ""),
            "headers": headers, "body": body, "_baseline": baseline}


def _load_source(a):
    """Turn whichever --burp/--curl/--har/--last was given into one request dict."""
    given = [x for x in (a.burp, a.curl, a.har, a.last) if x is not None and x is not False]
    if len(given) != 1:
        raise UserError("give exactly one of --burp, --curl, --har or --last", "bad-args")
    if a.burp:
        return _parse_raw_http(_read_source(a.burp), a.scheme)
    if a.curl:
        return _parse_curl(_read_source(a.curl))
    if a.har:
        return _parse_har_entry(_read_source(a.har), a.index)
    return _load_from_buffer(a.last, getattr(a, "host", None), getattr(a, "port", None),
                             getattr(a, "target", None))   # --last N


def _load_from_buffer(n, host=None, port=None, target=None):
    """Pull the Nth-most-recent request from the daemon's capture buffer."""
    from chromectl import daemon as d
    if not d._IN_DAEMON:
        raise UserError("replay --last reads the daemon capture buffer — start it "
                        "(chromectl daemon start), `buffer start TARGET`, and route "
                        "with --daemon", "bad-args")
    rec = d.buffer_get(-int(n), host=host, port=port, target=target or None)
    if rec is None and target and not d.has_capture(host, port, target):
        # the positional target is also the tab to send from, which need not be the captured one
        rec = d.buffer_get(-int(n), host=host, port=port)
    if rec is None:
        raise UserError("capture buffer is empty or index out of range "
                        "(see: chromectl --daemon buffer list)", "not-found")
    return {"method": rec["method"], "url": rec["url"],
            "headers": dict(rec.get("headers") or {}), "body": rec.get("body")}


def _cookies_for_url(session_file, url):
    """Build a Cookie header from an `auth save` file for this URL's host."""
    with open(session_file) as f:
        state = json.load(f)
    host = urlsplit(url).hostname or ""
    jar = []
    for ck in state.get("cookies", []):
        dom = (ck.get("domain") or "").lstrip(".")
        if dom and (host == dom or host.endswith("." + dom)):
            jar.append(f"{ck['name']}={ck['value']}")
    return "; ".join(jar)


def _apply_mutations(req, a, session_file=None):
    """Return a copy of req with CLI overrides + optional session cookies applied."""
    r = {"method": req["method"], "url": req["url"],
         "headers": dict(req["headers"]), "body": req.get("body")}
    if a.method:
        r["method"] = a.method
    if a.url:
        r["url"] = a.url
    if a.body is not None:
        r["body"] = a.body
    if a.body_file:
        r["body"] = _read_source(a.body_file)
    for rm in a.remove_header or []:
        for k in [k for k in r["headers"] if k.lower() == rm.lower()]:
            del r["headers"][k]
    set_names = set()
    for hv in a.set_header or []:
        if ":" not in hv:
            raise UserError(f"--set-header wants 'Name: value', got {hv!r}", "bad-args")
        k, v = hv.split(":", 1)
        set_names.add(k.strip().lower())
        for existing in [x for x in r["headers"] if x.lower() == k.strip().lower()]:
            del r["headers"][existing]
        r["headers"][k.strip()] = v.strip()
    r["_user_headers"] = set_names
    if a.body is not None or a.body_file:
        # The old length and framing describe the old body: the server would cut the new one
        # short, or wait for the rest. _send_raw adds the right length. A length the user
        # asked for stays, because a wrong one can be the point of the test.
        for stale in {"content-length", "transfer-encoding"} - set_names:
            for k in [k for k in r["headers"] if k.lower() == stale]:
                del r["headers"][k]
    if session_file:
        cookie = _cookies_for_url(session_file, r["url"])
        for existing in [x for x in r["headers"] if x.lower() == "cookie"]:
            del r["headers"][existing]
        if cookie:
            r["headers"]["Cookie"] = cookie
    return r


def _filter_accept_encoding(value):
    """Keep only the codings the raw engine can decode, so the server cannot pick br/zstd."""
    keep = []
    for part in str(value).split(","):
        tok = part.strip()
        if not tok:
            continue
        if tok.split(";", 1)[0].strip().lower() in ("gzip", "deflate", "identity"):
            keep.append(tok)
    return ", ".join(keep) if keep else "identity"


def _decode_layer(data, coding):
    """Decode one Content-Encoding layer. Returns (body | None, complete, note)."""
    import zlib
    if coding in ("gzip", "x-gzip"):
        d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            out = d.decompress(data)
            out += d.flush()
        except zlib.error as e:
            return None, False, f"content-encoding {coding} could not be decoded: {e}"
        if not d.eof:
            if out:
                return (out, False,
                        f"content-encoding {coding} was truncated; kept what decoded")
            return None, False, f"content-encoding {coding} was truncated and decoded to nothing"
        return out, True, None
    if coding == "deflate":
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            d = zlib.decompressobj(wbits)
            try:
                out = d.decompress(data)
                out += d.flush()
            except zlib.error:
                continue
            if d.eof:
                return out, True, None
            if out:
                return (out, False,
                        "content-encoding deflate was truncated; kept what decoded")
        return None, False, "content-encoding deflate could not be decoded"
    return None, False, f"content-encoding {coding} cannot be decoded"


def _decode_body(body, headers):
    """Decode Content-Encoding. Returns (body, note, encoded_bytes, kept_encoding)."""
    enc = _header_get(headers, "content-encoding")
    if not enc:
        return body, None, None, None
    codings = [c.strip().lower() for c in str(enc).split(",") if c.strip()]
    codings = [c for c in codings if c != "identity"]
    if not codings:
        return body, None, None, None
    unsupported = [c for c in codings if c not in ("gzip", "x-gzip", "deflate")]
    if unsupported:
        label = str(enc).strip().lower()
        names = ", ".join(unsupported)
        return (body, f"content-encoding {names} cannot be decoded; kept the encoded bytes",
                None, label)
    cur = body
    notes = []
    for coding in reversed(codings):
        res, complete, note = _decode_layer(cur, coding)
        if res is None:
            return (body, f"{note}; kept the encoded bytes",
                    None, str(enc).strip().lower())
        cur = res
        if note:
            notes.append(note)
        if not complete:
            break
    return cur, ("; ".join(notes) if notes else None), len(body), None


def _headers_from_resp(resp):
    out = {}
    for k, v in resp.getheaders():
        _add_header(out, k, v)
    return out


def _send_raw(req, timeout=30):
    """Out-of-band send with full header control (true Burp-Repeater semantics):
    no forbidden-header stripping, no redirect following (you see the 3xx)."""
    import http.client
    import socket
    import ssl
    u = urlsplit(req["url"])
    host, port = u.hostname, u.port or (443 if u.scheme == "https" else 80)
    path = (u.path or "/") + (("?" + u.query) if u.query else "")
    body = req.get("body")
    if isinstance(body, str):
        body = body.encode()
    headers = dict(req["headers"])
    asked = {h.lower() for h in req.get("_user_headers", ())}
    adjustments = []
    if "accept-encoding" not in asked:
        for k in list(headers):
            if k.lower() == "accept-encoding":
                old = headers[k]
                new = _filter_accept_encoding(old)
                if new != old:
                    headers[k] = new
                    adjustments.append({"name": k, "from": old, "to": new})
                break
    have = {k.lower() for k in headers}
    conn = None
    try:
        if u.scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=timeout,
                                               context=ssl._create_unverified_context())
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
            conn.sock = session.tcp_connect(host, port, timeout)
        conn.putrequest(req["method"], path, skip_host=True, skip_accept_encoding=True)
        for k, v in headers.items():
            conn.putheader(k, v)
        if "host" not in have:
            conn.putheader("Host", u.netloc)
        if body is not None and "content-length" not in have:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        data = resp.read()
        status = resp.status
        out_headers = _headers_from_resp(resp)
    except (socket.timeout, TimeoutError):
        raise UserError(f"replay timed out after {timeout}s", "timeout") from None
    except ConnectionRefusedError:
        raise UserError(f"connection refused: {host}:{port}", "connection") from None
    except OSError as e:
        raise UserError(f"connection failed: {e}", "connection") from None
    except http.client.HTTPException as e:
        raise UserError(f"connection failed: {e}", "connection") from None
    finally:
        if conn is not None:
            conn.close()
    note = encoded_bytes = kept_encoding = None
    if req["method"].upper() == "HEAD" or status in (204, 304):
        body_out = b""
    else:
        body_out, note, encoded_bytes, kept_encoding = _decode_body(data, out_headers)
    out = {"status": status, "headers": out_headers, "body": body_out,
           "_note": note, "_adjusted_headers": adjustments,
           "_kept_encoding": kept_encoding}
    if encoded_bytes is not None:
        out["_encoded_bytes"] = encoded_bytes
    return out


def _send_fetch(a, req):
    """Send through the live tab via fetch() — carries the real session, honest
    same-origin behavior. The browser drops forbidden headers; we report them."""
    dropped = sorted(k for k in req["headers"] if k.lower() in _FETCH_FORBIDDEN)
    headers = {k: v for k, v in req["headers"].items() if k.lower() not in _FETCH_FORBIDDEN}
    opts = {"method": req["method"], "headers": headers,
            "credentials": "include", "redirect": "manual"}
    body_js = f"opts.body = {json.dumps(req['body'])};" if req.get("body") is not None else ""
    js = f"""(async () => {{
      const opts = {json.dumps(opts)};
      {body_js}
      const r = await fetch({json.dumps(req['url'])}, opts);
      const body = await r.text();
      const h = {{}}; r.headers.forEach((v, k) => h[k] = v);
      return JSON.stringify({{status: r.status, headers: h, body: body, type: r.type}});
    }})()"""
    c, t = connect(a.host, a.port, a.attach or a.target)
    try:
        r = c.call("Runtime.evaluate", {"expression": js, "returnByValue": True,
                                        "awaitPromise": True, "userGesture": True})
        if "exceptionDetails" in r:
            ex = r["exceptionDetails"]
            raise UserError(ex.get("exception", {}).get("description",
                            ex.get("text", "fetch failed")), "js-exception")
        res = json.loads(r["result"]["value"])
    finally:
        c.close()
    res["body"] = res["body"].encode()
    res["_dropped"] = dropped
    if res.get("type") == "opaqueredirect":
        res["_note"] = ("fetch cannot read a redirect's status/Location — "
                        "use --engine raw to see the 3xx")
    return res


def _as_text(body, headers=None):
    if not isinstance(body, (bytes, bytearray)):
        return body or ""
    enc = _charset_of(headers) or "utf-8"
    try:
        return bytes(body).decode(enc, "replace")
    except (LookupError, UnicodeError):
        return bytes(body).decode("utf-8", "replace")


def _is_binary(body, headers=None):
    if not isinstance(body, (bytes, bytearray)) or not body:
        return False
    body = bytes(body)
    ct = str(_header_get(headers, "content-type") or "").lower()
    mime = ct.split(";", 1)[0].strip()
    if (mime != "image/svg+xml" and mime.startswith(("image/", "audio/", "video/", "font/"))
            or mime in {"application/octet-stream", "application/pdf", "application/zip",
                        "application/gzip", "application/x-gzip", "application/wasm"}):
        return True
    enc = _charset_of(headers)
    wide = bool(enc and enc.lower().replace("_", "-").startswith(("utf-16", "utf-32")))
    if b"\x00" in body[:4096] and not wide:
        return True
    textual = (mime.startswith("text/") or mime in {
        "application/json", "application/xml", "application/javascript",
        "application/xhtml+xml", "image/svg+xml", "application/x-www-form-urlencoded"})
    if enc:
        try:
            text = body.decode(enc)
        except (LookupError, UnicodeError):
            text = _as_text(body, headers)
    else:
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            if not textual:
                return True
            text = body.decode("utf-8", "replace")
    sample = text[:4096]
    bad = sum(1 for ch in sample if ord(ch) < 32 and ch not in "\r\n\t\f\b")
    return bad > max(8, len(sample) * 0.1)


def _body_bytes(body):
    if body is None:
        return b""
    if isinstance(body, str):
        return body.encode()
    return bytes(body)


_INSIGNIFICANT_DIFF_HEADERS = {"content-encoding", "content-length", "date",
                               "transfer-encoding"}


def _diff_responses(base, other):
    import difflib
    hb, ho = base["headers"], other["headers"]
    lb = {k.lower(): k for k in hb}
    lo = {k.lower(): k for k in ho}
    added = {lo[k]: ho[lo[k]] for k in lo if k not in lb}
    removed = {lb[k]: hb[lb[k]] for k in lb if k not in lo}
    changed = {lb[k]: [hb[lb[k]], ho[lo[k]]] for k in lb
               if k in lo and hb[lb[k]] != ho[lo[k]]}
    rb, ro = base.get("body"), other.get("body")
    binary = _is_binary(rb, hb) or _is_binary(ro, ho)
    # a HAR stores text bodies already decoded, so a text body is compared as text
    as_text = (isinstance(rb, str) or isinstance(ro, str)) and not binary
    bb, bo = (_body_bytes(_as_text(b, h) if as_text else b) for b, h in ((rb, hb), (ro, ho)))
    identical = bb == bo
    unified = ""
    if not identical and not binary:
        tb, to = _as_text(rb, hb), _as_text(ro, ho)
        unified = "".join(difflib.unified_diff(
            tb.splitlines(keepends=True), to.splitlines(keepends=True),
            "baseline", "replay", n=2))[:4000]
    diff_headers = {k.lower() for k in list(added) + list(removed) + list(changed)}
    status_changed = base["status"] != other["status"]
    significant = (status_changed or not identical
                   or any(n not in _INSIGNIFICANT_DIFF_HEADERS for n in diff_headers))
    return {"significant": significant,
            "status": [base["status"], other["status"]],
            "status_changed": status_changed,
            "headers": {"added": added, "removed": removed, "changed": changed},
            "body": {"baseline_bytes": len(bb), "replay_bytes": len(bo),
                     "identical": identical, "binary": binary, "unified": unified}}


def _do_send(a, req):
    return _send_fetch(a, req) if a.engine == "fetch" else _send_raw(req, a.timeout)


def _preview_text(res):
    body = res.get("body") or b""
    enc = res.get("_kept_encoding")
    if enc:
        return f"<{len(body)} bytes, {enc}-encoded>"
    if _is_binary(body, res.get("headers")):
        return f"<{len(body)} bytes, binary>"
    return _as_text(body, res.get("headers"))


def _fmt_replay_headers(headers):
    lines = []
    for k, v in (headers or {}).items():
        for value in (v if isinstance(v, list) else [v]):
            lines.append(f"{k}: {value}")
    return "\n".join(lines)


def cmd_replay(a):
    src = _load_source(a)
    if a.engine == "auto":
        a.engine = "fetch" if a.attach else "raw"
    if a.engine == "fetch" and (a.as_ or a.vs):
        raise UserError("--as/--vs need --engine raw (fetch uses the browser's "
                        "live session, not a supplied one)", "bad-args")

    primary = _apply_mutations(src, a, a.as_)
    res = _do_send(a, primary)

    diff = None
    if a.vs:
        other_req = _apply_mutations(src, a, a.vs)
        other_res = _send_raw(other_req, a.timeout)
        diff = _diff_responses(res, other_res)
    elif a.diff:
        base = src.get("_baseline")
        if not base:
            raise UserError("--diff needs a source that carries a response "
                            "(--har), or use --vs SESSION for two identities", "bad-args")
        diff = _diff_responses({"status": base["status"], "headers": base["headers"],
                                "body": base.get("body", "")}, res)

    body_text = _preview_text(res)
    req_body = primary.get("body")
    req_body_bytes = (len(req_body.encode()) if isinstance(req_body, str)
                      else len(req_body or b""))
    response = {"status": res["status"], "headers": res["headers"],
                "bytes": len(res["body"]), "body_preview": body_text[:a.bodycap]}
    if res.get("_encoded_bytes") is not None:
        response["encoded_bytes"] = res["_encoded_bytes"]
    payload = {"ok": True, "engine": a.engine,
               "request": {"method": primary["method"], "url": primary["url"],
                           "headers": len(primary["headers"]),
                           "body_bytes": req_body_bytes},
               "as": a.as_, "vs": a.vs,
               "response": response,
               "dropped_headers": res.get("_dropped", []),
               "note": res.get("_note"), "diff": diff}
    if res.get("_adjusted_headers"):
        payload["adjusted_headers"] = res["_adjusted_headers"]
    if a.out:
        with open(a.out, "wb") as f:
            f.write(res["body"] if isinstance(res["body"], bytes) else res["body"].encode())

    def render():
        console.print(Rule(f"[green]{esc(primary['method'])}[/green] {esc(primary['url'][:80])} "
                           f"[dim]({a.engine})[/dim]"))
        if a.as_:
            console.print(f"  [cyan]as[/cyan] {esc(a.as_)}")
        for adj in res.get("_adjusted_headers") or []:
            console.print(f"  [yellow]adjusted[/yellow] {esc(adj['name'])}: "
                          f"{esc(adj['from'])} → {esc(adj['to'])}")
        if res.get("_dropped"):
            console.print(f"  [yellow]dropped (forbidden in fetch):[/yellow] "
                          f"{esc(', '.join(res['_dropped']))}")
        if res.get("_note"):
            console.print(f"  [yellow]{esc(res['_note'])}[/yellow]")
        console.print(f"  → [bold]{res['status']}[/bold]  {len(res['body'])} bytes")
        if diff:
            s = diff["status"]
            console.print(Rule("[bold]diff[/bold]  "
                               f"baseline {s[0]} vs replay {s[1]}", style="dim"))
            h = diff["headers"]
            if h["added"]:
                console.print(f"  [green]+headers[/green] {esc(', '.join(h['added']))}")
            if h["removed"]:
                console.print(f"  [red]-headers[/red] {esc(', '.join(h['removed']))}")
            if h["changed"]:
                console.print(f"  [yellow]~headers[/yellow] {esc(', '.join(h['changed']))}")
            b = diff["body"]
            console.print(f"  body: {b['baseline_bytes']} → {b['replay_bytes']} bytes"
                          + ("  [dim](identical)[/dim]" if b["identical"] else ""))
            if b["unified"] and not b["identical"]:
                console.print(Syntax(b["unified"], "diff", theme="ansi_dark"))
        else:
            print(_fmt_replay_headers(res["headers"]))
            print("--- body ---")
            print(body_text[:a.bodycap] + (
                f"\n… [truncated, {len(body_text)} chars]" if len(body_text) > a.bodycap else ""))

    return emit(a, payload, render)


def cmd_seo(a):
    opened = False
    if a.target.startswith("http://") or a.target.startswith("https://"):
        t = _scratch_target(a, "— pass a target selector instead of a URL.")
        c = CDP(_target_ws(t)); opened = True
        c.call("Page.enable"); c.call("Page.navigate", {"url": a.target})
        deadline = time.time() + 15
        for m in session.events(c, deadline):
            if m is None:
                continue
            if m.get("method") == "Page.loadEventFired":
                break
        time.sleep(0.5)
        pg = dom.Page(c)
    else:
        pg, t = _dom_page(a)
    try:
        r = reading.seo(pg)
    finally:
        _dom_close(pg)
        if opened:
            close_target(a.host, a.port, t["id"])

    if a.json:
        return emit(a, r)

    def status(ok, warn=False):
        return "[green]✓[/green]" if ok else ("[yellow]⚠[/yellow]" if warn else "[red]✗[/red]")

    console.print(Rule(f"[bold]SEO audit[/bold] · {esc(r['url'])}"))
    tbl = Table(header_style="bold cyan", show_lines=False)
    tbl.add_column(""); tbl.add_column("check"); tbl.add_column("value", max_width=70)
    title_ok = 30 <= r["titleLen"] <= 60
    tbl.add_row(status(r["titleLen"] > 0, warn=not title_ok),
                "title", f"{esc(repr(r['title']))} ({r['titleLen']} chars)")
    desc_ok = 70 <= r["descLen"] <= 160
    tbl.add_row(status(r["descLen"] > 0, warn=not desc_ok),
                "meta description", (f"{esc(repr(r['desc'][:80]))} ({r['descLen']} chars)" if r["desc"] else "[red]missing[/red]"))
    tbl.add_row(status(bool(r["canonical"])), "canonical", esc(r["canonical"]) or "[red]missing[/red]")
    noindex = (r["robots"] or "").lower().find("noindex") >= 0
    tbl.add_row(status(not noindex, warn=noindex), "robots meta",
                (f"[red]{esc(r['robots'])}[/red]" if noindex else (esc(r["robots"]) or "(none = indexable)")))
    tbl.add_row(status(bool(r["viewport"])), "viewport", esc(r["viewport"]) or "[red]missing[/red]")
    tbl.add_row(status(bool(r["lang"])), "html lang", esc(r["lang"]) or "[yellow]not set[/yellow]")
    tbl.add_row(status(r["headings"]["h1"] == 1, warn=r["headings"]["h1"] != 1),
                "H1", f"{r['headings']['h1']}× " + (f"→ {esc(repr(r['h1'][0][:60]))}" if r["h1"] else "") +
                f"   (h2={r['headings']['h2']}, h3={r['headings']['h3']})")
    alt_ok = r["imgsNoAlt"] == 0
    tbl.add_row(status(alt_ok, warn=not alt_ok), "image alt",
                f"{r['images'] - r['imgsNoAlt']}/{r['images']} have alt"
                + (f"  [yellow]{r['imgsNoAlt']} missing[/yellow]" if r["imgsNoAlt"] else ""))
    thin = r["words"] < 300
    tbl.add_row(status(not thin, warn=thin), "word count",
                f"{r['words']} words" + ("  [yellow](thin)[/yellow]" if thin else ""))
    tbl.add_row("", "links", f"{r['links']} total · {r['internal']} internal · {r['external']} external · {r['nofollow']} nofollow")
    og_ok = bool(r["og"]["title"] and r["og"]["description"] and r["og"]["image"])
    tbl.add_row(status(og_ok, warn=not og_ok), "Open Graph",
                "title/desc/image " + ("all present" if og_ok else "incomplete") +
                (f"  img={esc(r['og']['image'][:40])}" if r["og"]["image"] else ""))
    tw_ok = bool(r["twitter"]["card"])
    tbl.add_row(status(tw_ok, warn=not tw_ok), "Twitter card", esc(r["twitter"]["card"]) or "[yellow]none[/yellow]")
    sd_ok = bool(r["jsonld"])
    tbl.add_row(status(sd_ok, warn=not sd_ok), "structured data (JSON-LD)",
                (esc(", ".join(map(str, r["jsonld"]))) if r["jsonld"] else "[yellow]none[/yellow]"))
    if r["hreflang"]:
        tbl.add_row("[green]✓[/green]", "hreflang", esc(", ".join(h["lang"] for h in r["hreflang"])))
    console.print(tbl)


def cmd_console(a):
    """Tail console.* messages, JS exceptions, and browser log entries."""
    c, t = connect(a.host, a.port, a.target)
    lvl_color = {"log": "white", "info": "cyan", "debug": "dim", "warning": "yellow",
                 "error": "red", "verbose": "dim"}
    quiet = getattr(a, "json", False)
    collected = []

    def render_arg(arg):
        if "value" in arg:
            return json.dumps(arg["value"]) if isinstance(arg["value"], (dict, list)) else str(arg["value"])
        return arg.get("description", arg.get("type", "?"))

    if not quiet:
        console.print(Panel(f"console on {esc(t.get('url', t['id']))}  —  Ctrl-C to stop",
                            border_style="cyan"))
    try:
        c.call("Runtime.enable")
        c.call("Log.enable")
        # process anything already buffered from the enable calls (Log replays entries)
        pending = list(c.buf); c.buf.clear()
        started = time.time()
        while True:
            for m in pending:
                if m.get("sessionId"):
                    continue                    # page-level console/log events only
                method = m.get("method"); p = m.get("params", {})
                if method == "Runtime.consoleAPICalled":
                    typ = p.get("type", "log")
                    text = " ".join(render_arg(x) for x in p.get("args", []))
                    collected.append({"kind": "console", "level": typ, "text": text})
                    if not quiet:
                        color = lvl_color.get(typ, "white")
                        console.print(f"[{color}]console.{esc(typ)}[/{color}] {esc(text)}",
                                      soft_wrap=True)
                elif method == "Runtime.exceptionThrown":
                    ex = p.get("exceptionDetails", {})
                    desc = ex.get("exception", {}).get("description") or ex.get("text", "")
                    collected.append({"kind": "exception", "level": "error", "text": desc})
                    if not quiet:
                        console.print(f"[bold red]UNCAUGHT[/bold red] "
                                      f"{esc(desc.splitlines()[0]) if desc else ''}",
                                      soft_wrap=True)
                elif method == "Log.entryAdded":
                    e = p.get("entry", {})
                    collected.append({"kind": "log", "level": e.get("level", "log"),
                                      "source": e.get("source", ""), "text": e.get("text", ""),
                                      "url": e.get("url", "")})
                    if not quiet:
                        color = lvl_color.get(e.get("level", "log"), "white")
                        console.print(f"[{color}]{esc(e.get('source',''))}/{esc(e.get('level',''))}[/{color}] "
                                      f"{esc(e.get('text',''))}  [dim]{esc(e.get('url',''))}[/dim]",
                                      soft_wrap=True)
            pending = []
            if a.max and time.time() - started > a.max:
                break
            try:
                pending = [c.q.get(timeout=0.5)]
            except queue.Empty:
                continue
            if pending and "__error__" in pending[0]:
                break
    except KeyboardInterrupt:
        if not quiet:
            console.print("\n[dim]stopped[/dim]")
    finally:
        c.close()
    if quiet:
        out_json({"ok": True, "url": t.get("url", ""), "count": len(collected),
                  "messages": collected})
    return collected


def _watch_summary(rec):
    """One `watch` entry from a RequestLog record (same field names as before)."""
    req = rec.get("req") or {}
    resp = rec.get("resp")
    r = resp or {}
    status = None
    if resp is not None:
        status = rec.get("statusCode") if rec.get("statusCode") is not None else r.get("status")
    out = {"status": status, "type": rec.get("type") or "",
           "url": r.get("url") or req.get("url", ""),
           "mime": r.get("mimeType", "")}
    if rec.get("bodyErr"):
        out["error"] = rec["bodyErr"]
    if rec.get("from"):
        out["from"] = rec["from"]
    if rec.get("type") == "WebSocket":
        out["messages"] = dict(rec.get("messages") or {"sent": 0, "received": 0})
    if rec.get("type") == "EventSource":
        out["events"] = int(rec.get("events") or 0)
    return out


def cmd_watch(a):
    """Tail network activity.

    Bounded by --max seconds so an agent can call it without hanging forever;
    with --json the whole tail comes back as one array at the end.
    """
    c, t = connect(a.host, a.port, a.target)
    quiet = getattr(a, "json", False)
    log = netlog.RequestLog(main_frame_id=t.get("id"))

    def show(rec):
        if quiet:
            return
        s = _watch_summary(rec)
        if s["status"] is None:
            console.print(f"[red]ERR[/red] [dim]{(s['type'] or ''):11}[/dim] "
                          f"{esc((s['url'] or '')[:90])} [red]{esc(s.get('error', ''))}[/red]")
            return
        status = s["status"]
        color = "green" if status < 300 else "yellow" if status < 400 else "red"
        extra = f" [dim]{esc(s['from'])}[/dim]" if s.get("from") else ""
        console.print(f"[{color}]{status}[/{color}] [dim]{(s['type'] or ''):11}[/dim] "
                      f"{esc((s['url'] or '')[:90])}{extra}")

    log.on_record = show
    if not quiet:
        stop = f"{a.max}s" if a.max else "Ctrl-C"
        console.print(Panel(f"live network on {esc(t.get('url', t['id']))}  —  {stop} to stop",
                            border_style="cyan"))
    try:
        c.start_network(wait=True)
        started = time.time()
        while True:
            if a.max and time.time() - started > a.max:
                break
            m = c.next(0.2)
            if m is None:
                continue
            if isinstance(m, dict) and "__error__" in m:
                break
            if isinstance(m, dict) and m.get("id") is not None:
                continue
            log.feed(m)
    except KeyboardInterrupt:
        if not quiet:
            console.print("\n[dim]stopped[/dim]")
    finally:
        c.close()
    records = [_watch_summary(r) for r in log.records]
    if quiet:
        out_json({"ok": True, "url": t.get("url", ""), "count": len(records),
                  "requests": records})
    return records


# --------------------------------------------------------------------------
# navigation history, storage, auth state, a11y, interception, downloads
# --------------------------------------------------------------------------
def _history_move(a, delta):
    """Step the tab's navigation history by delta entries (-1 back, +1 forward)."""
    c, t = connect(a.host, a.port, a.target)
    try:
        c.call("Page.enable")
        h = c.call("Page.getNavigationHistory")
        idx, entries = h["currentIndex"], h["entries"]
        want = idx + delta
        if not (0 <= want < len(entries)):
            where = "back" if delta < 0 else "forward"
            raise UserError(f"no history to go {where}", "no-history")
        target_entry = entries[want]
        c.call("Page.navigateToHistoryEntry", {"entryId": target_entry["id"]})
        time.sleep(0.3)
        url = target_entry.get("url", "")
        word = "back" if delta < 0 else "forward"
        return emit(a, {"ok": True, "url": url, "index": want, "entries": len(entries)},
                    lambda: console.print(f"[green]{word}[/green] → {esc(url)}"))
    finally:
        c.close()


def cmd_back(a):
    return _history_move(a, -1)


def cmd_forward(a):
    return _history_move(a, +1)


def cmd_reload(a):
    c, t = connect(a.host, a.port, a.target, allow_wedged=True)
    _apply_dialog_policy(c, a)
    recovering = c._page_enabled and not c._page_ready.is_set()
    c.start_network()
    try:
        deadline = c.begun + a.timeout + TIMEOUT_MARGIN
        c.deadline = deadline
        c.call("Page.reload", {"ignoreCache": bool(a.hard)})
        loaded = False
        for m in session.events(c, deadline):
            if m is None:
                if recovering and c._page_ready.is_set():
                    with contextlib.suppress(Exception):
                        r = c.call("Runtime.evaluate",
                                   {"expression": RELOAD_STATE_JS, "returnByValue": True})
                        _href, ready, typ = r["result"]["value"]
                        if ready == "complete" and typ == "reload":
                            loaded = True
                            break
                continue
            if m.get("method") == "Page.loadEventFired":
                loaded = True
                break
        c.deadline = None
        out = {"ok": True, "url": t.get("url", ""), "hard": bool(a.hard), "loaded": loaded}
        obs = _report(c, out)

        def render():
            console.print(f"[green]reloaded[/green] {esc(t.get('url',''))}"
                          f" {'(loaded)' if loaded else '(load not confirmed)'}")
            _render_report(obs)

        return emit(a, out, render)
    finally:
        _note_inflight(c, t)
        c.deadline = None
        c.close()


# --- web storage -----------------------------------------------------------
def _storage_area(a):
    return "sessionStorage" if getattr(a, "session", False) else "localStorage"


def _storage_eval(c, expr):
    r = c.call("Runtime.evaluate", {"expression": expr, "returnByValue": True,
                                    "awaitPromise": True})
    if "exceptionDetails" in r:
        ex = r["exceptionDetails"]
        msg = ex.get("exception", {}).get("description", ex.get("text", ""))
        # a page on about:blank or a sandboxed origin has no storage at all
        raise UserError(f"storage unavailable on this page: {msg}", "no-storage")
    return r["result"].get("value")


def cmd_storage(a):
    """Read or write localStorage / sessionStorage for the tab's origin."""
    area = _storage_area(a)
    c, t = connect(a.host, a.port, a.target)
    try:
        if a.clear:
            _storage_eval(c, f"{area}.clear()")
            return emit(a, {"ok": True, "area": area, "cleared": True},
                        lambda: console.print(f"[green]cleared[/green] {area}"))
        changed = []
        for item in a.set:
            if "=" not in item:
                raise UserError(f"bad --set {item!r} — use key=value", "bad-args")
            k, v = item.split("=", 1)
            _storage_eval(c, f"{area}.setItem({json.dumps(k)},{json.dumps(v)})")
            changed.append(k)
        for k in a.remove:
            _storage_eval(c, f"{area}.removeItem({json.dumps(k)})")
            changed.append(k)
        if a.get:
            val = _storage_eval(c, f"{area}.getItem({json.dumps(a.get)})")
            return emit(a, {"ok": True, "area": area, "key": a.get, "value": val},
                        lambda: print(val) if val is not None else console.print("[dim]null[/dim]"))
        items = _storage_eval(c, f"Object.fromEntries(Object.entries({area}))") or {}

        def render():
            if changed:
                console.print(f"[green]updated[/green] {area}: {esc(', '.join(changed))}")
            tbl = Table(title=f"{area} · {esc(t.get('url','')[:50])}", header_style="bold cyan")
            tbl.add_column("key"); tbl.add_column("value", max_width=60)
            for k, v in items.items():
                tbl.add_row(esc(k), esc(str(v)[:60]))
            console.print(tbl)
            console.print(f"[dim]{len(items)} keys[/dim]")

        return emit(a, {"ok": True, "area": area, "url": t.get("url", ""),
                        "changed": changed, "items": items}, render)
    finally:
        c.close()


# --- auth / storage state --------------------------------------------------
def _origin_of(url):
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme in ("http", "https") else ""


def cmd_auth(a):
    """Save or restore a login: cookies browser-wide + per-origin web storage.

    The point is to log in once and replay the session into a fresh --ephemeral
    instance, instead of copying a whole real Chrome profile just for its cookies.
    """
    if a.action == "save":
        return _auth_save(a)
    return _auth_load(a)


def _auth_save(a):
    c, _ = connect(a.host, a.port, "browser", require_page=False)
    try:
        cookies = c.call("Storage.getCookies").get("cookies", [])
    finally:
        c.close()
    origins = []
    pages = _attachable(list_targets(a.host, a.port))
    wanted = {_origin_of(u) for u in a.origin} if a.origin else None
    for t in pages:
        origin = _origin_of(t.get("url", ""))
        if not origin or (wanted is not None and origin not in wanted):
            continue
        if any(o["origin"] == origin for o in origins):
            continue
        pc = CDP(_target_ws(t))
        try:
            local = _storage_eval(pc, "Object.fromEntries(Object.entries(localStorage))") or {}
            session = _storage_eval(pc, "Object.fromEntries(Object.entries(sessionStorage))") or {}
        except UserError:
            local, session = {}, {}      # about:blank and friends simply have none
        finally:
            pc.close()
        origins.append({"origin": origin, "localStorage": local, "sessionStorage": session})
    state = {"version": 1, "saved": time.strftime("%Y-%m-%dT%H:%M:%S"),
             "cookies": cookies, "origins": origins}
    with open(a.file, "w") as f:
        json.dump(state, f, indent=2)
    os.chmod(a.file, 0o600)              # it is a live session — don't leave it world-readable

    def render():
        console.print(f"[green]saved[/green] {len(cookies)} cookies, "
                      f"{len(origins)} origin(s) → {esc(a.file)}")
        console.print("[yellow]note:[/yellow] this file is a live login. Treat it like a password.")

    return emit(a, {"ok": True, "file": os.path.abspath(a.file), "cookies": len(cookies),
                    "origins": [o["origin"] for o in origins]}, render)


def _auth_load(a):
    if not os.path.exists(a.file):
        raise UserError(f"no such file: {a.file}", "bad-args")
    with open(a.file) as f:
        try:
            state = json.load(f)
        except ValueError as e:
            raise UserError(f"{a.file} is not an `auth save` file: {e}", "bad-args") from None
    if not isinstance(state, dict):
        raise UserError(f"{a.file} is not an `auth save` file", "bad-args")
    cookies = state.get("cookies", [])
    c, _ = connect(a.host, a.port, "browser", require_page=False)
    try:
        if cookies:
            c.call("Storage.setCookies", {"cookies": cookies})
    finally:
        c.close()
    restored, skipped, tabs, kind = [], [], [], None
    open_docs = _attachable(list_targets(a.host, a.port))
    for o in state.get("origins", []):
        areas = {k: {n: str(v) for n, v in (o.get(k) or {}).items()}
                 for k in ("localStorage", "sessionStorage")}
        if not any(areas.values()):
            continue
        # Web storage is per-origin and only reachable from a document on it.
        # Prefer a window already sitting on that origin — it saves a round trip,
        # and on a browser with no tab model it is the only way in. Only park a
        # fresh tab when there isn't one.
        t = next((t for t in open_docs if _origin_of(t.get("url", "")) == o["origin"]), None)
        opened, keep = t is None, a.keep_tabs
        try:
            if opened:
                t, _state = open_tab(a.host, a.port, o["origin"] + "/")
            pc = CDP(_target_ws(t))
            try:
                # one evaluation, so the page cannot navigate between the check and the writes
                _storage_eval(pc, f"""(() => {{
                  if (location.origin !== {json.dumps(o["origin"])})
                    throw new Error('the site moved to ' + location.origin);
                  for (const [area, items] of Object.entries({json.dumps(areas)}))
                    for (const [k, v] of Object.entries(items)) window[area].setItem(k, v);
                }})()""")
            finally:
                pc.close()
            restored.append(o["origin"])
            # sessionStorage exists only in its own tab: closing that one would undo the restore
            keep = keep or bool(areas["sessionStorage"])
            if opened and keep:
                tabs.append({"origin": o["origin"], "id": t["id"]})
        except UserError as e:
            # unreachable, moved, or no tab model (Electron). The cookies already landed,
            # so report the gap instead of throwing all of it away.
            skipped.append({"origin": o["origin"], "reason": str(e)})
            kind, keep = kind or e.kind, False
        finally:
            if opened and t and not keep:    # never close a window we found already open
                close_target(a.host, a.port, t["id"])

    def render():
        console.print(f"[green]restored[/green] {len(cookies)} cookies"
                      + (f", storage for {len(restored)} origin(s)" if restored else ""))
        for x in tabs:
            console.print(f"[dim]left open:[/dim] {esc(x['origin'])} [dim]{x['id']} "
                          f"(sessionStorage exists only in its own tab)[/dim]")
        for x in skipped:
            console.print(f"[yellow]skipped[/yellow] {esc(x['origin'])}: {esc(x['reason'])}")

    report = {"cookies": len(cookies), "origins": restored, "tabs": tabs, "skipped": skipped}
    if skipped:
        if not a.json:
            render()
        raise UserError(f"web storage was not restored for "
                        f"{', '.join(x['origin'] for x in skipped)}", kind, **report)
    return emit(a, {"ok": True, **report}, render)


# --- accessibility tree ----------------------------------------------------
BORING_ROLES = {"none", "presentation", "generic", "InlineTextBox", "StaticText", "LineBreak"}


def cmd_a11y(a):
    """Dump the accessibility tree — what a screen reader (and an agent) sees."""
    c, t = connect(a.host, a.port, a.target)
    try:
        c.call("Accessibility.enable")
        nodes = c.call("Accessibility.getFullAXTree", timeout=60).get("nodes", [])
    finally:
        c.close()

    def prop(n, key):
        v = n.get(key) or {}
        return v.get("value") if isinstance(v, dict) else v

    by_id = {n["nodeId"]: n for n in nodes}
    kept = []
    for n in nodes:
        role = prop(n, "role") or ""
        if n.get("ignored"):
            continue
        if not a.all and role in BORING_ROLES:
            continue
        kept.append({
            "id": n["nodeId"],
            "role": role,
            "name": prop(n, "name") or "",
            "value": prop(n, "value"),
            "description": prop(n, "description") or "",
            "depth": 0,
            "parent": n.get("parentId"),
        })
    index = {k["id"]: k for k in kept}
    for k in kept:                       # depth against the kept subset, not the raw tree
        d, p = 0, k["parent"]
        while p is not None and d < 64:
            if p in index:
                d += 1
            p = by_id.get(p, {}).get("parentId")
        k["depth"] = d
    if a.max:
        kept = kept[:a.max]

    def render():
        console.print(f"[bold]accessibility tree[/bold] [dim]{esc(t.get('url','')[:70])}[/dim]")
        for k in kept:
            pad = "  " * min(k["depth"], 12)
            name = f" [white]{esc(repr(k['name'][:60]))}[/white]" if k["name"] else ""
            val = f" [dim]= {esc(str(k['value'])[:30])}[/dim]" if k["value"] not in (None, "") else ""
            console.print(f"{pad}[cyan]{esc(k['role'])}[/cyan]{name}{val}")
        console.print(f"[dim]{len(kept)} nodes[/dim]")

    for k in kept:
        k.pop("parent", None)
    return emit(a, {"ok": True, "url": t.get("url", ""), "count": len(kept), "nodes": kept},
                render)


# --- request interception --------------------------------------------------
def cmd_intercept(a):
    """Block, stub, or rewrite requests while the session is held.

    `capture` reads traffic; this one changes it — block a tracker, serve a fixed
    JSON body for an endpoint, or add a header to everything.
    """
    stubs = []
    for spec in a.stub:
        if "=" not in spec:
            raise UserError(f"bad --stub {spec!r} — use PATTERN=FILE", "bad-args")
        pat, path = spec.split("=", 1)
        if not os.path.exists(path):
            raise UserError(f"no such stub file: {path}", "bad-args")
        with open(path, "rb") as f:
            stubs.append((pat, f.read(), path))
    headers = {}
    for h in a.header:
        if ":" not in h:
            raise UserError(f"bad --header {h!r} — use 'Name: value'", "bad-args")
        k, v = h.split(":", 1)
        headers[k.strip()] = v.strip()
    if not (a.block or stubs or headers):
        raise UserError("nothing to do — pass --block, --stub or --header", "bad-args")

    import fnmatch

    def matches(url, pat):
        return fnmatch.fnmatch(url, pat) or pat in url

    quiet = getattr(a, "json", False)
    c, t = connect(a.host, a.port, a.target)
    log = []
    try:
        patterns = [{"urlPattern": "*", "requestStage": "Request"}]
        c.call("Fetch.enable", {"patterns": patterns})
        if not quiet:
            stop = f"{a.max}s" if a.max else "Ctrl-C"
            console.print(Panel(f"intercepting on {esc(t.get('url', t['id']))}  —  {stop} to stop",
                                border_style="cyan"))
        started = time.time()
        while True:
            # Time is up only once nothing is waiting: Fetch.disable releases every request
            # still paused, and it would let the blocked ones through. The 5 s are for a
            # page that never stops asking.
            spent = time.time() - started
            over = a.max and spent > a.max
            if over and spent > a.max + 5:
                break
            m = c.next(0.1 if over else 0.3)
            if m is None:
                if over:
                    break
                continue
            if "__error__" in m:
                break
            if m.get("sessionId"):
                continue
            if m.get("method") != "Fetch.requestPaused":
                continue
            p = m["params"]
            rid, url = p["requestId"], p["request"]["url"]
            action, detail = "continue", ""
            try:
                hit = next((s for s in stubs if matches(url, s[0])), None)
                if any(matches(url, b) for b in a.block):
                    c.call("Fetch.failRequest", {"requestId": rid, "errorReason": "BlockedByClient"})
                    action, detail = "block", ""
                elif hit:
                    c.call("Fetch.fulfillRequest", {
                        "requestId": rid, "responseCode": a.status,
                        "responseHeaders": [{"name": "content-type", "value": a.content_type}],
                        "body": base64.b64encode(hit[1]).decode()})
                    action, detail = "stub", hit[2]
                elif headers:
                    merged = dict(p["request"].get("headers", {}))
                    merged.update(headers)
                    c.call("Fetch.continueRequest", {
                        "requestId": rid,
                        "headers": [{"name": k, "value": v} for k, v in merged.items()]})
                    action = "headers"
                else:
                    c.call("Fetch.continueRequest", {"requestId": rid})
            except CDPError:
                continue                 # request died before we answered — nothing to do
            log.append({"action": action, "url": url, "detail": detail})
            if not quiet and action != "continue":
                color = {"block": "red", "stub": "yellow", "headers": "cyan"}[action]
                console.print(f"[{color}]{action:8}[/{color}] {esc(url[:90])} "
                              f"[dim]{esc(detail)}[/dim]")
    except KeyboardInterrupt:
        if not quiet:
            console.print("\n[dim]stopped[/dim]")
    finally:
        try:
            c.call("Fetch.disable", timeout=5)
        except Exception:
            pass
        c.close()
    counts = {}
    for e in log:
        counts[e["action"]] = counts.get(e["action"], 0) + 1
    if quiet:
        out_json({"ok": True, "counts": counts, "count": len(log), "requests": log})
    elif not a.max:
        console.print(f"[dim]{counts}[/dim]")
    return log


# --- downloads -------------------------------------------------------------
def cmd_download(a):
    """Arm downloads to a directory and wait for them to finish.

    Headless Chrome drops downloads on the floor unless download behavior is set
    on the session, so this arms it, optionally navigates, and waits.
    """
    outdir = os.path.abspath(os.path.expanduser(a.dir))
    os.makedirs(outdir, exist_ok=True)
    c, t = connect(a.host, a.port, a.target)
    quiet = getattr(a, "json", False)
    done, seen = [], {}
    try:
        c.call("Browser.setDownloadBehavior",
               {"behavior": "allowAndName", "downloadPath": outdir, "eventsEnabled": True})
        c.call("Page.enable")
        if a.url:
            c.call("Page.navigate", {"url": a.url})
        if not quiet:
            console.print(Panel(f"downloads → {esc(outdir)}  —  waiting up to {a.wait}s",
                                border_style="cyan"))
        deadline = time.time() + a.wait
        stop = False
        while time.time() < deadline and not stop:
            try:
                for m in session.events(c, min(deadline, time.time() + 0.3)):
                    if m is None:
                        continue
                    method, p = m.get("method"), m.get("params", {})
                    if method == "Browser.downloadWillBegin":
                        seen[p["guid"]] = p.get("suggestedFilename", p["guid"])
                        if not quiet:
                            console.print(f"[cyan]start[/cyan] {esc(seen[p['guid']])}")
                    elif method == "Browser.downloadProgress" and p.get("state") in ("completed", "canceled"):
                        name = seen.get(p["guid"], p["guid"])
                        # allowAndName stores the file under its guid, not its display name
                        stored = os.path.join(outdir, p["guid"])
                        final = os.path.join(outdir, name)
                        if p["state"] == "completed" and os.path.exists(stored):
                            try:
                                os.replace(stored, final)
                            except OSError:
                                final = stored
                        done.append({"name": name, "state": p["state"],
                                     "path": final if p["state"] == "completed" else None,
                                     "bytes": int(p.get("receivedBytes") or 0)})
                        if not quiet:
                            color = "green" if p["state"] == "completed" else "red"
                            console.print(f"[{color}]{p['state']}[/{color}] {esc(name)}")
                        if not a.all:
                            stop = True
                            break
            except ConnectionError:
                break
    finally:
        c.close()
    if not done and not quiet:
        console.print("[yellow]no downloads completed[/yellow] "
                      "[dim](pass --url, or trigger one in the tab while this runs)[/dim]")
    return emit(a, {"ok": bool(done), "dir": outdir, "count": len(done), "downloads": done},
                lambda: None)


# --------------------------------------------------------------------------
# agent skill (teach a coding agent this CLI, wherever it is installed)
# --------------------------------------------------------------------------
SKILL_DEFAULT_DIR = os.path.expanduser("~/.claude/skills")


def _command_table():
    """The full command surface as a Markdown table, generated from the parser."""
    lines = ["| command | usage | what |", "|---|---|---|"]
    for r in _surface():
        alias = f" ({'/'.join(r['aliases'])})" if r["aliases"] else ""
        usage = " ".join(r["args"] + r["options"]).replace("|", "\\|")
        lines.append(f"| `{r['command']}{alias}` | `{usage}` | {r['help']} |")
    return "\n".join(lines)


def _error_kind_list():
    """The `error.kind` vocabulary as one inline Markdown line, from ERROR_KINDS."""
    return ", ".join(f"`{k}`" for k in ERROR_KINDS if k != "error")


def _skill_text():
    """SKILL.md with the generated bits filled in, so they can never drift."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "SKILL.md")
    if not os.path.exists(path):
        raise UserError("SKILL.md is missing from the installed package", "missing-dep")
    with open(path, encoding="utf-8") as f:
        body = f.read()
    return (body.replace("<!-- COMMANDS -->", _command_table())
                .replace("<!-- ERROR-KINDS -->", _error_kind_list()))


def _skill_install(root=None):
    """Write the skill under `root` (default: where Claude Code looks). Returns its path."""
    dest = os.path.join(os.path.expanduser(root or SKILL_DEFAULT_DIR), "chromectl", "SKILL.md")
    text = _skill_text()
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest, "w", encoding="utf-8") as f:
        f.write(text)
    return dest


def cmd_skill(a):
    """Print or install the agent skill.

    AGENTS.md only helps inside this repo, but chromectl is installed globally —
    so the docs have to ship with the binary and land where an agent will look.
    """
    text = _skill_text()
    if a.action == "print":
        emit(a, {"ok": True, "text": text}, lambda: print(text))
        return text
    root = os.path.expanduser(a.dir or SKILL_DEFAULT_DIR)
    dest = os.path.join(root, "chromectl", "SKILL.md")
    if os.path.exists(dest) and not a.force:
        raise UserError(f"{dest} already exists — pass --force to overwrite", "exists")
    _skill_install(root)

    def render():
        console.print(f"[green]installed[/green] skill → {esc(dest)}")
        console.print("[dim]agents that read this directory will pick it up next session[/dim]")

    return emit(a, {"ok": True, "path": dest, "chars": len(text)}, render)


# --------------------------------------------------------------------------
# client: the fast Go front-end that talks to the daemon
# --------------------------------------------------------------------------
# A tiny statically-linked binary that forwards a command to a running
# `chromectl daemon` over its socket and prints the reply — skipping Python's
# import cost on every call. It INSTALLS AS `chromectl` (the front-facing
# command) and falls back to the Python CLI `chromectl-py` when no daemon is up
# or the command can't be routed. Distinct names mean no PATH shadowing or self-
# exec. We only *install* it here; build_client.sh cross-compiles the binaries
# into dist/cx/ under the asset names below (built as cx-<os>-<arch>, installed
# as `chromectl`).
BIN_DIR = os.path.expanduser("~/.chromectl/bin")
CLIENT_REPO = "unh00k3d/chromectl"


def _client_asset_name(system, machine):
    """Map (platform.system(), platform.machine()) → the release asset filename.

    HARD CONTRACT with build_client.sh, which cross-compiles into dist/cx/ under
    exactly these names — change one side and you must change the other.
    """
    os_map = {"Linux": "linux", "Darwin": "darwin", "Windows": "windows"}
    arch_map = {"x86_64": "amd64", "amd64": "amd64",
                "aarch64": "arm64", "arm64": "arm64"}
    o = os_map.get(system)
    a = arch_map.get((machine or "").lower())
    if not o or not a:
        raise UserError(
            f"no prebuilt cx for {system}/{machine!r}; build it from source with "
            "chromectl client install --build", "not-found")
    name = f"cx-{o}-{a}"
    if o == "windows":
        name += ".exe"
    return name


def _client_bin_path():
    import platform
    # The fast client is the front-facing `chromectl`; the Python CLI installs as
    # `chromectl-py`, which this binary falls back to (distinct names, no shadowing).
    name = "chromectl.exe" if platform.system() == "Windows" else "chromectl"
    return os.path.join(BIN_DIR, name)


def _client_installed():
    """Is the native front-end there? install.sh puts a link to chromectl-py in its place
    on a platform that has no binary, and that is not it."""
    path = _client_bin_path()
    return os.path.isfile(path) and not os.path.islink(path)


def _client_on_path():
    """Is ~/.chromectl/bin on PATH, so a bare `chromectl` resolves to the fast client?"""
    want = os.path.normcase(os.path.normpath(BIN_DIR))
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if entry and os.path.normcase(os.path.normpath(entry)) == want:
            return True
    return False


def _http_get(url, final_url=False):
    """The body at a URL, or with final_url where its redirects lead. Raises OSError.

    A Python from python.org comes without CA certificates and trusts nobody. curl has
    those of the system, so it gets the second try, and verifies like the first."""
    import shutil
    import ssl
    import subprocess
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            return r.geturl() if final_url else r.read()
    except urllib.error.URLError as e:
        if not isinstance(e.reason, ssl.SSLCertVerificationError) or not shutil.which("curl"):
            raise
    extra = ["-o", os.devnull, "-w", "%{url_effective}"] if final_url else []
    p = subprocess.run(["curl", "-fsSL", "--max-time", "60", *extra, url], capture_output=True)
    if p.returncode:
        raise OSError(p.stderr.decode(errors="replace").strip() or f"curl failed ({p.returncode})")
    return p.stdout.decode() if final_url else p.stdout


def _client_download(asset, bin_path):
    """Fetch the asset from the GitHub release and verify its sha256."""
    import hashlib
    from chromectl import __version__ as version       # its release carries the binaries
    base = f"https://github.com/{CLIENT_REPO}/releases/download/v{version}"
    try:
        data = _http_get(f"{base}/{asset}")
        sums = _http_get(f"{base}/SHA256SUMS").decode()
    except OSError as e:
        raise UserError(
            f"could not download {asset} from the v{version} release [{e}] — "
            "install from a local build with --from dist/cx/ or --build instead",
            "not-found")
    want = None
    for line in sums.splitlines():
        parts = line.split()
        # SHA256SUMS lines are "<hex>  <name>" (binary marker: "*<name>")
        if len(parts) >= 2 and parts[-1].lstrip("*") == asset:
            want = parts[0].lower()
            break
    if not want:
        raise UserError(f"{asset} is not listed in the release SHA256SUMS", "tool-failed")
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        raise UserError(
            f"sha256 mismatch for {asset}: expected {want}, got {got}", "tool-failed")
    with open(bin_path, "wb") as f:
        f.write(data)


def _client_install(from_=None, build=False):
    """Put the native front-end at _client_bin_path(). Returns where it came from.

    The file is prepared next to its place and then renamed over it. Writing into the old
    one fails on Linux while it runs, makes macOS kill the next start of a signed binary,
    and would follow a link into the Python package."""
    import platform
    import shutil
    import subprocess
    import tempfile
    asset = _client_asset_name(platform.system(), platform.machine())
    bin_path = _client_bin_path()
    os.makedirs(BIN_DIR, exist_ok=True)
    fd, new = tempfile.mkstemp(prefix=".chromectl-", dir=BIN_DIR)
    os.close(fd)
    try:
        if from_:
            src = os.path.expanduser(from_)
            if os.path.isdir(src):
                cand = os.path.join(src, asset)
                if not os.path.exists(cand):
                    raise UserError(f"{asset} not found in {src}", "not-found")
                src = cand
            elif not os.path.exists(src):
                raise UserError(f"no such file: {src}", "not-found")
            shutil.copyfile(src, new)
            source = "local"
        elif build:
            if not shutil.which("go"):
                raise UserError(
                    "go is not on PATH — install Go to build cx from source", "missing-dep")
            root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            cxdir = os.path.join(root, "client", "cx")   # the Go module lives here (no root go.mod)
            if not os.path.isdir(cxdir):
                raise UserError("client/cx source not found — --build needs a source checkout; "
                                "use --from or a release download instead", "not-found")
            r = subprocess.run(["go", "build", "-o", new, "."],
                               cwd=cxdir, capture_output=True, text=True)
            if r.returncode != 0:
                raise UserError(
                    "go build failed: " + (r.stderr.strip() or r.stdout.strip()),
                    "tool-failed")
            source = "build"
        else:
            _client_download(asset, new)
            source = "download"
        os.chmod(new, 0o755)
        os.replace(new, bin_path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(new)
    return source


def cmd_client(a):
    """Install / inspect / remove the fast Go client (installs as `chromectl`)."""
    action = a.action or "status"
    bin_path = _client_bin_path()

    if action == "status":
        installed = _client_installed()

        def render():
            if installed:
                console.print(f"[green]fast client installed[/green] → {esc(bin_path)}")
            else:
                console.print("[yellow]fast client not installed[/yellow] "
                              "(chromectl-py client install)")
            if not _client_on_path():
                console.print('[dim]note: ~/.chromectl/bin must be FIRST on PATH — '
                              'export PATH="$HOME/.chromectl/bin:$PATH"[/dim]')
        return emit(a, {"ok": True, "installed": installed,
                        "path": bin_path if installed else None,
                        "on_path": _client_on_path()}, render)

    if action == "uninstall":
        removed = False
        if _client_installed():
            os.remove(bin_path)
            removed = True
        return emit(a, {"ok": True, "removed": removed},
                    lambda: console.print(f"[green]removed[/green] {esc(bin_path)}" if removed
                                          else "[yellow]nothing to remove[/yellow]"))

    source = _client_install(a.from_, a.build)

    def render():
        console.print(f"[green]installed fast client[/green] → {esc(bin_path)} [dim]({source})[/dim]")
        if _client_on_path():
            console.print("[dim]calls to [cyan]chromectl[/cyan] now go through the daemon "
                          "(falling back to chromectl-py automatically)[/dim]")
        else:
            console.print('[yellow]put ~/.chromectl/bin FIRST on PATH[/yellow] so `chromectl` '
                          'resolves to the fast client:\n'
                          '  export PATH="$HOME/.chromectl/bin:$PATH"')
    return emit(a, {"ok": True, "installed": bin_path, "source": source}, render)


# --------------------------------------------------------------------------
# setup, doctor, completion, upgrade, uninstall: chromectl/maintain.py
# --------------------------------------------------------------------------
def _maintain(name):
    """The handler `name` of chromectl.maintain, imported only when it is used."""
    def cmd(a):
        from chromectl import maintain
        return getattr(maintain, name)(a)
    return cmd


SETUP_STEPS = ("browser", "front-end", "path", "completion", "skill", "daemon", "test")


# --------------------------------------------------------------------------
# argument parsing
# --------------------------------------------------------------------------
def _timeout_arg(unit):
    """argparse type: `5s`, `800ms`, or a plain number in this command's unit ("s"/"ms").

    Returns seconds, so every command can set CDP.deadline the same way.
    """
    scale = 1.0 if unit == "s" else 0.001

    def parse(text):
        s = str(text).strip().lower()
        try:
            if s.endswith("ms"):
                return float(s[:-2]) / 1000.0
            if s.endswith("s"):
                return float(s[:-1])
            return float(s) * scale
        except ValueError:
            plain = "seconds" if unit == "s" else "milliseconds"
            raise argparse.ArgumentTypeError(
                f"invalid timeout {text!r}: use {plain} (e.g. 5 or 800) or a unit (5s, 800ms)")

    return parse


def build_parser():
    p = Parser(
        prog="chromectl", description="Friendly CLI for the Chrome DevTools Protocol.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__.split("Quick start:")[1] if "Quick start:" in __doc__ else "")
    from chromectl import __version__
    p.add_argument("--version", action="version", version=f"chromectl {__version__}",
                   help="print the version of chromectl (`version` is about the browser)")
    p.add_argument("--host", default=os.environ.get("CDP_HOST", "localhost"),
                   help="host of the browser's debug port (default localhost, or $CDP_HOST)")
    p.add_argument("--port", type=int, default=int(os.environ.get("CDP_PORT", "9222")),
                   help="debug port of the browser (default 9222, or $CDP_PORT)")
    p.add_argument("-i", "--instance", metavar="NAME",
                   help="target a managed instance by name/port (from `chromectl instances`)")
    p.add_argument("--daemon", action="store_true",
                   help="route this command through a running `chromectl daemon` (warm connections)")
    sub = p.add_subparsers(dest="cmd", required=True)

    jsonopt = argparse.ArgumentParser(add_help=False)
    jsonopt.add_argument("--json", action="store_true", help="machine-readable JSON output")

    def target_arg(sp, required=False):
        sp.add_argument("target", nargs=None if required else "?", default="",
                        help="target: id-prefix, url/title substring, 'browser', or empty=first page")

    sp = sub.add_parser("list", aliases=["ls"], parents=[jsonopt], help="list open targets (tabs)")
    sp.set_defaults(fn=cmd_list)
    sp = sub.add_parser("start", parents=[jsonopt],
                        help="launch a browser (headless by default) or any Electron app")
    # `chromectl start --port N` is the spelling everyone reaches for, but --port is a
    # global. SUPPRESS lets it be accepted here too without clobbering the global default.
    sp.add_argument("--port", type=int, default=argparse.SUPPRESS,
                    help="debug port to listen on (default 9222)")
    sp.add_argument("--host", default=argparse.SUPPRESS, help="bind host (default localhost)")
    sp.add_argument("--name", help="label this instance (target later with -i NAME)")
    sp.add_argument("--auto-port", action="store_true", help="pick a free port instead of --port")
    sp.add_argument("--profile", help="user-data-dir (default: persistent ~/.chromectl/profiles/<name>)")
    sp.add_argument("--ephemeral", action="store_true",
                    help="use a throwaway profile in /tmp (no persistence) instead of the default")
    sp.add_argument("--headful", action="store_true", help="show the window")
    sp.add_argument("--stealth", action="store_true",
                    help="drop automation tells at launch (navigator.webdriver, infobar, "
                         "headless window size); pair with `hook stealth` for the JS layer")
    sp.add_argument("--binary", help="path to a Chrome/Chromium binary")
    sp.add_argument("--app", metavar="PATH",
                    help="launch any Electron-based app instead of Chrome (a name on PATH or a "
                         "path); it keeps its own profile/login — no --user-data-dir is injected")
    sp.add_argument("--wait", type=float, metavar="SECONDS",
                    help="how long to wait for the debug port (default 12; 45 with --app)")
    sp.add_argument("--copy-profile", action="store_true",
                    help="copy your real Chrome profile (logins/cookies) into --profile first")
    sp.add_argument("--from-profile", metavar="PATH",
                    help="copy from this profile dir instead of auto-detecting")
    sp.add_argument("--proxy", metavar="URL",
                    help="proxy for this instance: [scheme://][user:pass@]host:port "
                         "(http, https, socks4, socks5; default scheme http)")
    sp.add_argument("--proxy-auth", metavar="USER:PASS",
                    help="proxy credentials, instead of putting them in --proxy")
    sp.add_argument("--proxy-bypass", metavar="LIST",
                    help="hosts that skip the proxy, e.g. 'localhost,*.internal'")
    sp.add_argument("--proxy-pac", metavar="URL", help="use a PAC file instead of --proxy")
    sp.add_argument("--chrome-arg", action="append", metavar="FLAG",
                    help="extra Chrome flag, repeatable (also: put them after a bare `--`)")
    sp.add_argument("chrome_args", nargs="*", metavar="FLAG",
                    help="anything after a bare `--` is passed straight to Chrome")
    sp.set_defaults(fn=cmd_start)

    sp = sub.add_parser("instances", aliases=["ps"], parents=[jsonopt],
                        help="list managed Chrome instances and their status")
    sp.add_argument("--prune", action="store_true", help="forget instances that are no longer up")
    sp.set_defaults(fn=cmd_instances)

    sp = sub.add_parser("adopt", parents=[jsonopt],
                        help="record an already-running browser/app on a debug port so -i NAME works")
    sp.add_argument("port_arg", nargs="?", metavar="PORT", help="debug port (default: --port)")
    sp.add_argument("--name", help="label this instance (default: from its user agent)")
    sp.add_argument("--force", action="store_true", help="replace an existing entry of that name")
    sp.set_defaults(fn=cmd_adopt)

    sp = sub.add_parser("stop", parents=[jsonopt],
                        help="stop a managed instance (by name/port) or --all")
    sp.add_argument("which", nargs="?", help="instance name or port")
    sp.add_argument("--all", action="store_true", help="stop every managed instance")
    sp.add_argument("--purge", action="store_true", help="also delete the instance's profile dir")
    sp.add_argument("--forget", action="store_true",
                    help="drop it from the registry without stopping the process")
    sp.add_argument("--force", action="store_true",
                    help="kill even an adopted instance (it is somebody's real app)")
    sp.set_defaults(fn=cmd_stop)

    sp = sub.add_parser("version", parents=[jsonopt], help="browser + protocol version"); sp.set_defaults(fn=cmd_version)

    sp = sub.add_parser("cheat", aliases=["commands"], parents=[jsonopt],
                        help="print the entire command surface in one call (agent-friendly)")
    sp.set_defaults(fn=cmd_cheat)

    sp = sub.add_parser("open", parents=[jsonopt], help="open a new tab at URL")
    sp.add_argument("url"); sp.set_defaults(fn=cmd_open)

    sp = sub.add_parser("close", parents=[jsonopt], help="close a tab")
    target_arg(sp, required=True); sp.set_defaults(fn=cmd_close)

    def dialog_args(sp):
        sp.add_argument("--on-dialog", choices=["accept", "dismiss"],
                        help="answer JS dialogs accept/dismiss (default: dismiss; beforeunload accepted)")
        sp.add_argument("--dialog-text", metavar="TEXT",
                        help="prompt() answer when accepting a dialog")

    sp = sub.add_parser("goto", aliases=["nav"], parents=[jsonopt], help="navigate a tab to URL")
    target_arg(sp); sp.add_argument("url")
    sp.add_argument("--timeout", type=_timeout_arg("s"), default=15,
                    help="seconds (default 15); 5s / 800ms also work")
    sp.add_argument("--wait", choices=["load", "domcontentloaded", "networkidle", "none"],
                    default="load", help="what to wait for (default load; SPAs: networkidle)")
    sp.add_argument("--wait-for-text", dest="wait_for_text", metavar="STR",
                    help="then wait until this text is visible")
    sp.add_argument("--wait-for-selector", dest="wait_for_selector", metavar="CSS",
                    help="then wait until this selector is visible")
    dialog_args(sp)
    sp.set_defaults(fn=cmd_goto)

    sp = sub.add_parser("eval", aliases=["js"], parents=[jsonopt], help="run JavaScript in a tab")
    target_arg(sp); sp.add_argument("js", nargs="*", help="JS expression (let/const may be re-declared)")
    sp.add_argument("--file", metavar="PATH", help="run the script in this file instead")
    dialog_args(sp)
    sp.set_defaults(fn=cmd_eval)

    sp = sub.add_parser("html", parents=[jsonopt], help="dump a tab's HTML")
    target_arg(sp); sp.add_argument("--out"); sp.add_argument("--max", type=int, default=4000)
    sp.set_defaults(fn=cmd_html)

    sp = sub.add_parser("text", parents=[jsonopt], help="dump a tab's visible text")
    target_arg(sp)
    sp.add_argument("--frame", metavar="SUBSTRING", help="only this frame (URL, name or id)")
    sp.set_defaults(fn=cmd_text)

    sp = sub.add_parser("cookies", parents=[jsonopt], help="list, set, delete or clear cookies")
    sp.add_argument("--set", action="append", default=[], metavar="NAME=VALUE",
                    help="set a cookie (repeatable)")
    sp.add_argument("--delete", action="append", default=[], metavar="NAME",
                    help="delete a cookie by name (repeatable)")
    sp.add_argument("--clear", action="store_true", help="clear ALL browser cookies")
    sp.add_argument("--url", help="URL the cookie belongs to (default: the tab's)")
    sp.add_argument("--domain", help="cookie domain (default: from --url)")
    target_arg(sp); sp.set_defaults(fn=cmd_cookies)

    sp = sub.add_parser("screenshot", aliases=["shot"], parents=[jsonopt], help="capture a screenshot")
    target_arg(sp); sp.add_argument("--out"); sp.add_argument("--full", action="store_true",
                                                              help="full-page (beyond viewport)")
    sp.set_defaults(fn=cmd_screenshot)

    sp = sub.add_parser("pdf", parents=[jsonopt], help="print a tab to PDF")
    target_arg(sp); sp.add_argument("--out"); sp.set_defaults(fn=cmd_pdf)

    def loc_args(sp, at=False):
        sp.add_argument("--ref", type=int, help="index from the last `snapshot`")
        sp.add_argument("--selector", help="CSS selector (`>>>` crosses an open shadow root)")
        sp.add_argument("--text", help="visible-text locator")
        sp.add_argument("--role", help="ARIA role (with optional --name)")
        sp.add_argument("--name", help="accessible name (with --role; case-insensitive substring)")
        sp.add_argument("--exact", action="store_true", help="--name/--text must match exactly")
        sp.add_argument("--frame", metavar="SUBSTRING",
                        help="restrict the search to frames whose URL, name or id matches")
        if at:
            sp.add_argument("--at", metavar="X,Y",
                            help="viewport CSS px point to click/hover instead of a locator")
        sp.add_argument("--timeout", type=_timeout_arg("ms"), default=10.0,
                        help="ms (default 10000); 5s / 800ms also work")

    sp = sub.add_parser("read", parents=[jsonopt], help="extract main content as clean Markdown")
    target_arg(sp); sp.add_argument("--out", help="save Markdown to file")
    sp.add_argument("--max", type=int, default=6000, help="max chars to print (default 6000)")
    sp.add_argument("--frame", metavar="SUBSTRING", help="only this frame (URL, name or id)")
    sp.set_defaults(fn=cmd_read)

    sp = sub.add_parser("extract", parents=[jsonopt], help="scrape fields to JSON: --field name=selector[@attr][]")
    target_arg(sp)
    sp.add_argument("--field", action="append", required=True, metavar="name=sel",
                    help="repeatable; @attr for an attribute, [] suffix for all matches")
    sp.add_argument("--frame", metavar="SUBSTRING", help="only this frame (URL, name or id)")
    sp.set_defaults(fn=cmd_extract)

    sp = sub.add_parser("links", parents=[jsonopt], help="list page links (text + href)")
    target_arg(sp)
    sp.add_argument("--frame", metavar="SUBSTRING", help="only this frame (URL, name or id)")
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--internal", action="store_true", help="only same-host links")
    g.add_argument("--external", action="store_true", help="only off-host links")
    sp.set_defaults(fn=cmd_links)

    sp = sub.add_parser("wait", parents=[jsonopt], help="wait for a selector/text/url/network-idle")
    target_arg(sp)
    sp.add_argument("--selector"); sp.add_argument("--text"); sp.add_argument("--url")
    sp.add_argument("--network-idle", dest="network_idle", action="store_true")
    sp.add_argument("--gone", action="store_true", help="wait for it to DISAPPEAR (selector/text)")
    sp.add_argument("--frame", metavar="SUBSTRING", help="only this frame (URL, name or id)")
    sp.add_argument("--timeout", type=_timeout_arg("ms"), default=10.0,
                    help="ms (default 10000); 5s / 800ms also work")
    dialog_args(sp)
    sp.set_defaults(fn=cmd_wait)

    sp = sub.add_parser("fill-form", parents=[jsonopt], help="fill multiple fields, optionally submit")
    target_arg(sp, required=True)
    sp.add_argument("--frame", metavar="SUBSTRING", help="only this frame (URL, name or id)")
    sp.add_argument("--set", action="append", required=True, metavar="sel=value",
                    help="repeatable: CSS selector = value")
    sp.add_argument("--submit", metavar="SELECTOR", help="click this selector after filling")
    sp.add_argument("--enter", action="store_true", help="press Enter on the last field instead")
    sp.add_argument("--timeout", type=_timeout_arg("ms"), default=10.0,
                    help="ms (default 10000); 5s / 800ms also work")
    dialog_args(sp)
    sp.set_defaults(fn=cmd_fillform)

    sp = sub.add_parser("perf", parents=[jsonopt], help="measure Core Web Vitals (+ optional trace)")
    sp.add_argument("url", nargs="?", help="URL to open+measure (omit with --attach)")
    sp.add_argument("--attach", metavar="TARGET", help="measure an existing tab")
    sp.add_argument("--reload", action="store_true", help="with --attach: reload while measuring")
    sp.add_argument("--wait", type=float, default=3, help="seconds to settle after load (default 3)")
    sp.add_argument("--out", help="also save a raw trace (.json) loadable in DevTools Performance")
    sp.set_defaults(fn=cmd_perf)

    sp = sub.add_parser("lighthouse", aliases=["lh"], parents=[jsonopt], help="run a Lighthouse audit (needs `npm i -g lighthouse`)")
    sp.add_argument("url")
    sp.add_argument("--categories", help="comma list: performance,accessibility,best-practices,seo,pwa")
    sp.add_argument("--preset", choices=["desktop", "mobile"], default="mobile")
    sp.add_argument("--out", help="save the full JSON report")
    sp.set_defaults(fn=cmd_lighthouse)

    sp = sub.add_parser("snapshot", aliases=["snap"], parents=[jsonopt], help="list interactive elements; saves refs")
    target_arg(sp); sp.add_argument("--out", help="write refs here (default ~/.chromectl/snaps/<instance>-<tab-id>.json)")
    sp.add_argument("--no-save", dest="no_save", action="store_true",
                    help="list only; leave the saved refs alone (for monitors and loggers)")
    sp.add_argument("--max", type=int, default=200,
                    help="cap the list (default 200); viewport and <main> elements are kept first")
    sp.add_argument("--frame", metavar="SUBSTRING", help="only this frame (URL, name or id)")
    sp.set_defaults(fn=cmd_snapshot)

    sp = sub.add_parser("expand", parents=[jsonopt],
                        help='open a tree/menu by names, level by level: --path "A > B > C"')
    target_arg(sp)
    sp.add_argument("--path", required=True, metavar='"A > B > C"', help="item names separated by >")
    sp.add_argument("--frame", metavar="SUBSTRING", help="only this frame (URL, name or id)")
    sp.add_argument("--timeout", type=_timeout_arg("ms"), default=10.0,
                    help="ms per level (default 10000); 5s / 800ms also work")
    dialog_args(sp)
    sp.set_defaults(fn=cmd_expand)

    sp = sub.add_parser("click", parents=[jsonopt], help="click an element (auto-waits until actionable)")
    target_arg(sp); loc_args(sp, at=True)
    sp.add_argument("--modifiers", metavar="LIST",
                    help="comma-separated modifiers held during the click: Shift, Ctrl, Alt, Meta, Mod")
    dialog_args(sp)
    sp.set_defaults(fn=cmd_click)

    sp = sub.add_parser("dblclick", parents=[jsonopt],
                        help="double-click an element (two full press/release pairs)")
    target_arg(sp); loc_args(sp, at=True)
    sp.add_argument("--modifiers", metavar="LIST",
                    help="comma-separated modifiers held during the click: Shift, Ctrl, Alt, Meta, Mod")
    dialog_args(sp)
    sp.set_defaults(fn=cmd_dblclick)

    sp = sub.add_parser("rightclick", parents=[jsonopt], help="right-click an element (fires contextmenu)")
    target_arg(sp); loc_args(sp, at=True)
    sp.add_argument("--modifiers", metavar="LIST",
                    help="comma-separated modifiers held during the click: Shift, Ctrl, Alt, Meta, Mod")
    dialog_args(sp)
    sp.set_defaults(fn=cmd_rightclick)

    sp = sub.add_parser("scroll", parents=[jsonopt],
                        help="scroll the page or an element with real wheel events")
    target_arg(sp); loc_args(sp)
    sp.add_argument("--by", metavar="DX,DY",
                    help="wheel delta (one value means DY; negative scrolls up/left)")
    sp.add_argument("--to", choices=["top", "bottom"], help="scroll to the start or the end")
    sp.add_argument("--into", action="store_true",
                    help="with a locator: scroll that element into view")
    sp.add_argument("--until-text", dest="until_text", metavar="TEXT",
                    help="keep scrolling until TEXT is visible or the end is reached")
    dialog_args(sp)
    sp.set_defaults(fn=cmd_scroll)

    sp = sub.add_parser("drag", parents=[jsonopt],
                        help="drag from a locator/--at to a locator/--to/--by (pointer or native HTML5)")
    target_arg(sp); loc_args(sp, at=True)
    sp.add_argument("--to", metavar="X,Y", help="destination viewport CSS px")
    sp.add_argument("--by", metavar="DX,DY", help="destination relative to the source")
    sp.add_argument("--to-ref", dest="to_ref", type=int,
                    help="destination index from the last `snapshot`")
    sp.add_argument("--to-selector", dest="to_selector", help="destination CSS selector")
    sp.add_argument("--to-text", dest="to_text", help="destination visible-text locator")
    sp.add_argument("--to-role", dest="to_role", help="destination ARIA role")
    sp.add_argument("--to-name", dest="to_name", help="destination accessible name (with --to-role)")
    sp.add_argument("--to-exact", dest="to_exact", action="store_true",
                    help="--to-name/--to-text must match exactly")
    sp.add_argument("--steps", type=int, default=10,
                    help="intermediate mouse moves (default 10)")
    dialog_args(sp)
    sp.set_defaults(fn=cmd_drag)

    sp = sub.add_parser("fill", parents=[jsonopt], help="fill an input, textarea, contenteditable or select")
    target_arg(sp, required=True); sp.add_argument("value", nargs="+"); loc_args(sp)
    sp.add_argument("--enter", action="store_true", help="press Enter after")
    dialog_args(sp)
    sp.set_defaults(fn=cmd_fill)

    sp = sub.add_parser("hover", parents=[jsonopt], help="hover an element")
    target_arg(sp); loc_args(sp, at=True); dialog_args(sp); sp.set_defaults(fn=cmd_hover)

    sp = sub.add_parser("emulate", parents=[jsonopt], help="device/geo/network/color-scheme/UA emulation")
    target_arg(sp)
    sp.add_argument("--width", type=int); sp.add_argument("--height", type=int)
    sp.add_argument("--scale", type=float, default=1); sp.add_argument("--mobile", action="store_true")
    sp.add_argument("--geo", metavar="LAT,LON", help="geolocation override")
    sp.add_argument("--throttle", choices=list(THROTTLE), help="network conditions preset")
    sp.add_argument("--color", choices=["light", "dark"], help="prefers-color-scheme")
    sp.add_argument("--ua", help="user-agent override")
    sp.add_argument("--shot", metavar="PATH", help="screenshot after applying (in-session)")
    sp.add_argument("--hold", action="store_true", help="keep session open so overrides persist")
    sp.add_argument("--clear", action="store_true", help="clear all overrides")
    sp.set_defaults(fn=cmd_emulate)

    sp = sub.add_parser("resize", parents=[jsonopt], help="set viewport size (device metrics)")
    target_arg(sp); sp.add_argument("width", type=int); sp.add_argument("height", type=int)
    sp.add_argument("--scale", type=float, default=1); sp.add_argument("--mobile", action="store_true")
    sp.add_argument("--shot", metavar="PATH"); sp.add_argument("--hold", action="store_true")
    sp.set_defaults(fn=cmd_resize)

    sp = sub.add_parser("press", parents=[jsonopt], help="press key(s): Enter, Tab, ArrowDown, a, …")
    target_arg(sp, required=True); sp.add_argument("keys", nargs="+")
    sp.add_argument("--selector", help="focus this CSS selector first")
    sp.add_argument("--frame", metavar="SUBSTRING", help="with --selector: only this frame")
    dialog_args(sp)
    sp.set_defaults(fn=cmd_press)

    sp = sub.add_parser("type", parents=[jsonopt], help="type text into the focused (or --selector) element")
    target_arg(sp, required=True); sp.add_argument("text", nargs="+")
    sp.add_argument("--selector", help="focus this CSS selector first")
    sp.add_argument("--frame", metavar="SUBSTRING", help="with --selector: only this frame")
    sp.add_argument("--enter", action="store_true", help="press Enter after")
    dialog_args(sp)
    sp.set_defaults(fn=cmd_type)

    sp = sub.add_parser("upload", parents=[jsonopt], help="set files on a file <input>")
    target_arg(sp, required=True); sp.add_argument("--selector", required=True, help="CSS selector of the file input")
    sp.add_argument("--frame", metavar="SUBSTRING", help="only this frame (URL, name or id)")
    sp.add_argument("files", nargs="+", help="local file path(s)")
    sp.set_defaults(fn=cmd_upload)

    sp = sub.add_parser("dialog", parents=[jsonopt], help="auto-accept/dismiss JS dialogs (holds session)")
    target_arg(sp)
    g = sp.add_mutually_exclusive_group()
    g.add_argument("--accept", action="store_true", default=True)
    g.add_argument("--dismiss", dest="accept", action="store_false")
    sp.add_argument("--text", help="promptText for prompt() dialogs")
    sp.add_argument("--max", type=float, default=0, help="stop after N seconds (0 = until Ctrl-C)")
    sp.set_defaults(fn=cmd_dialog)

    sp = sub.add_parser("heapsnapshot", aliases=["heap"], parents=[jsonopt], help="capture a V8 heap snapshot")
    target_arg(sp); sp.add_argument("--out"); sp.set_defaults(fn=cmd_heapsnapshot)

    sp = sub.add_parser("run", parents=[jsonopt], help="run a sequence of steps in one process (script/batch)")
    sp.add_argument("file", nargs="?", help="steps file, or '-'/omitted = stdin")
    sp.add_argument("--step", action="append", metavar="CMD", help="a step (repeatable), instead of a file")
    sp.add_argument("--target", default="", help="default target for steps that omit one")
    sp.add_argument("--keep-going", action="store_true", help="continue after a failing step")
    dialog_args(sp)
    sp.set_defaults(fn=cmd_run)

    sp = sub.add_parser("back", parents=[jsonopt], help="go back in history")
    target_arg(sp); sp.set_defaults(fn=cmd_back)

    sp = sub.add_parser("forward", parents=[jsonopt], help="go forward in history")
    target_arg(sp); sp.set_defaults(fn=cmd_forward)

    sp = sub.add_parser("reload", parents=[jsonopt], help="reload a tab")
    target_arg(sp)
    sp.add_argument("--hard", action="store_true", help="bypass the cache")
    sp.add_argument("--timeout", type=_timeout_arg("s"), default=15,
                    help="seconds to await load (default 15); 5s / 800ms also work")
    dialog_args(sp)
    sp.set_defaults(fn=cmd_reload)

    sp = sub.add_parser("storage", parents=[jsonopt],
                        help="read/write localStorage or sessionStorage")
    target_arg(sp)
    sp.add_argument("--session", action="store_true", help="sessionStorage instead of localStorage")
    sp.add_argument("--get", metavar="KEY", help="read one key")
    sp.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="set a key (repeatable)")
    sp.add_argument("--remove", action="append", default=[], metavar="KEY",
                    help="remove a key (repeatable)")
    sp.add_argument("--clear", action="store_true", help="clear the whole area")
    sp.set_defaults(fn=cmd_storage)

    sp = sub.add_parser("auth", parents=[jsonopt],
                        help="save/load a login (cookies + per-origin web storage)")
    sp.add_argument("action", choices=["save", "load"])
    sp.add_argument("file", help="storage-state JSON file")
    sp.add_argument("--origin", action="append", default=[], metavar="URL",
                    help="save: limit web storage to these origins (repeatable)")
    sp.add_argument("--keep-tabs", action="store_true",
                    help="load: leave the tabs opened to restore each origin")
    sp.set_defaults(fn=cmd_auth)

    sp = sub.add_parser("a11y", aliases=["ax"], parents=[jsonopt],
                        help="dump the accessibility tree (roles + names)")
    target_arg(sp)
    sp.add_argument("--all", action="store_true", help="include generic/presentational nodes")
    sp.add_argument("--max", type=int, default=0, help="cap the number of nodes")
    sp.set_defaults(fn=cmd_a11y)

    sp = sub.add_parser("intercept", parents=[jsonopt],
                        help="block, stub or rewrite requests (holds session)")
    target_arg(sp)
    sp.add_argument("--block", action="append", default=[], metavar="PATTERN",
                    help="fail requests matching this glob/substring (repeatable)")
    sp.add_argument("--stub", action="append", default=[], metavar="PATTERN=FILE",
                    help="serve FILE for requests matching PATTERN (repeatable)")
    sp.add_argument("--header", action="append", default=[], metavar="'Name: value'",
                    help="add a request header to everything (repeatable)")
    sp.add_argument("--status", type=int, default=200, help="status code for --stub")
    sp.add_argument("--content-type", default="application/json", help="content-type for --stub")
    sp.add_argument("--max", type=float, default=0, help="stop after N seconds (0 = until Ctrl-C)")
    sp.set_defaults(fn=cmd_intercept)

    sp = sub.add_parser("download", parents=[jsonopt],
                        help="arm downloads to a directory and wait")
    target_arg(sp)
    sp.add_argument("--dir", default="./downloads", help="where files land (default ./downloads)")
    sp.add_argument("--url", help="navigate the tab here after arming")
    sp.add_argument("--wait", type=float, default=30, help="seconds to wait (default 30)")
    sp.add_argument("--all", action="store_true", help="keep waiting for more than one file")
    sp.set_defaults(fn=cmd_download)

    sp = sub.add_parser("skill", parents=[jsonopt],
                        help="print or install the agent skill for this CLI")
    sp.add_argument("action", nargs="?", default="print", choices=["print", "install"])
    sp.add_argument("--dir", help="install root (default ~/.claude/skills)")
    sp.add_argument("--force", action="store_true", help="overwrite an existing skill")
    sp.set_defaults(fn=cmd_skill)

    sp = sub.add_parser("raw", aliases=["cmd"], parents=[jsonopt], help="send a raw CDP command")
    target_arg(sp); sp.add_argument("method"); sp.add_argument("params", nargs="?",
                                                               help="params as JSON")
    sp.set_defaults(fn=cmd_raw)

    sp = sub.add_parser("repl", help="interactive CDP prompt for a target")
    target_arg(sp); sp.set_defaults(fn=cmd_repl)

    sp = sub.add_parser("proto", parents=[jsonopt], help="look up protocol domains/commands/events")
    sp.add_argument("query", nargs="?", help="Domain | Domain.command | Domain.event")
    sp.set_defaults(fn=cmd_proto)

    sp = sub.add_parser("watch", parents=[jsonopt], help="live-tail network requests of a tab")
    target_arg(sp); sp.add_argument("--max", type=float, default=0,
                                    help="stop after N seconds (0 = until Ctrl-C)")
    sp.set_defaults(fn=cmd_watch)

    sp = sub.add_parser("console", aliases=["logs"], parents=[jsonopt], help="tail console messages + JS errors")
    target_arg(sp); sp.add_argument("--max", type=float, default=0,
                                    help="stop after N seconds (0 = until Ctrl-C)")
    sp.set_defaults(fn=cmd_console)

    sp = sub.add_parser("seo", parents=[jsonopt], help="on-page SEO audit of a tab or URL")
    sp.add_argument("target", nargs="?", default="",
                    help="a URL (opens+audits+closes) OR a target selector for a loaded tab")
    sp.set_defaults(fn=cmd_seo)

    sp = sub.add_parser("capture", parents=[jsonopt],
                        help="Burp-style full request/response capture")
    sp.add_argument("url", nargs="?", help="URL to open+capture (omit with --attach)")
    sp.add_argument("--attach", metavar="TARGET", help="capture an existing tab instead of opening one")
    sp.add_argument("--reload", action="store_true", help="with --attach: reload to capture from start")
    sp.add_argument("--type", help="filter by resource type substring (document/xhr/fetch/script/image…)")
    sp.add_argument("--print", type=int, default=3, help="how many full transactions to print (default 3)")
    sp.add_argument("--out", help="write ALL transactions raw to this file")
    sp.add_argument("--har", help="write a .har file (loadable in DevTools/Burp)")
    sp.add_argument("--no-bodies", action="store_true", help="skip fetching response bodies")
    sp.add_argument("--bodycap", type=int, default=1600, help="max body chars printed to console")
    sp.add_argument("--max", type=float, default=20, help="max capture seconds")
    sp.add_argument("--quiet", type=float, default=1.5, help="stop after this many idle seconds post-load")
    sp.set_defaults(fn=cmd_capture)

    sp = sub.add_parser("replay", parents=[jsonopt],
                        help="re-send a captured/imported request (Burp/curl/HAR), tampered, "
                             "through the live session or out-of-band")
    src = sp.add_argument_group("source (give exactly one)")
    src.add_argument("--burp", metavar="FILE", help="raw HTTP/1.1 request file (Burp save); - for stdin")
    src.add_argument("--curl", metavar="FILE", help="file with a `curl` command (Copy as cURL); - for stdin")
    src.add_argument("--har", metavar="FILE", help="a .har file (use --index to pick an entry)")
    src.add_argument("--last", metavar="N", type=int, nargs="?", const=1, default=None,
                     help="replay the Nth-most-recent request from the daemon capture buffer "
                          "(bare --last = most recent); needs --daemon + `buffer start`")
    sp.add_argument("--index", type=int, default=0, help="which HAR entry to replay (default 0)")
    sp.add_argument("--scheme", default="https", choices=["http", "https"],
                    help="scheme for a raw request with a relative path (default https)")
    mut = sp.add_argument_group("mutations")
    mut.add_argument("--method", help="override the HTTP method")
    mut.add_argument("--url", help="override the full URL")
    mut.add_argument("--set-header", metavar="'Name: value'", action="append",
                     help="add/replace a header (repeatable)")
    mut.add_argument("--remove-header", metavar="NAME", action="append",
                     help="drop a header (repeatable)")
    mut.add_argument("--body", help="replace the request body")
    mut.add_argument("--body-file", metavar="FILE", help="replace the request body from a file")
    ident = sp.add_argument_group("identity & diff (raw engine)")
    ident.add_argument("--as", dest="as_", metavar="SESSION.json",
                       help="send with cookies from an `auth save` file (raw engine)")
    ident.add_argument("--vs", metavar="SESSION.json",
                       help="also send as this second identity and diff the two responses")
    ident.add_argument("--diff", action="store_true",
                       help="diff the replay against the response stored in the source (--har)")
    sp.add_argument("--engine", choices=["auto", "raw", "fetch"], default="auto",
                    help="raw = out-of-band, full header control, sees redirects; "
                         "fetch = through --attach tab, real session; auto = fetch if --attach else raw")
    sp.add_argument("--attach", metavar="TARGET", help="tab to run the fetch engine in")
    target_arg(sp)
    sp.add_argument("--timeout", type=_timeout_arg("s"), default=30,
                    help="raw send timeout (seconds; 5s / 800ms also work)")
    sp.add_argument("--out", metavar="FILE", help="write the response body to a file")
    sp.add_argument("--bodycap", type=int, default=2000, help="max body chars shown")
    sp.set_defaults(fn=cmd_replay)

    sp = sub.add_parser("daemon", parents=[jsonopt],
                        help="run a resident process holding warm CDP connections")
    sp.add_argument("action", nargs="?", choices=["start", "stop", "status"],
                    help="start | stop | status (default status)")
    sp.add_argument("--foreground", action="store_true",
                    help="with start: run in this terminal instead of backgrounding")
    sp.set_defaults(fn=cmd_daemon)

    sp = sub.add_parser("buffer", parents=[jsonopt],
                        help="daemon-resident tap on live network traffic: start/stop/list, "
                             "subscribe to a live stream, feed replay --last (needs --daemon)")
    sp.add_argument("action", nargs="?", choices=["start", "stop", "list", "subscribe"],
                    metavar="{start,stop,list,subscribe}",
                    help="start TARGET | stop | list | subscribe (live stream); default list")
    target_arg(sp)
    sp.add_argument("--maxlen", type=int, default=1000, help="start: ring buffer size (default 1000)")
    sp.add_argument("--backlog", type=int, default=0,
                    help="subscribe: replay the last N buffered requests before streaming live")
    sp.add_argument("--max", type=int, default=0,
                    help="list: rows to show (default 50); subscribe: stop after N seconds "
                         "(0 = until Ctrl-C)")
    sp.set_defaults(fn=cmd_buffer)

    sp = sub.add_parser("hook", parents=[jsonopt],
                        help="run JS before any page script (stealth patches / API hooks); "
                             "resident across tabs with --daemon")
    sp.add_argument("action", nargs="?", choices=["add", "stealth", "list", "remove", "clear"],
                    metavar="{add,stealth,list,remove,clear}",
                    help="stealth (anti-fingerprint bundle) | add | list | remove ID | clear; "
                         "default list")
    target_arg(sp)
    sp.add_argument("--source", metavar="JS", help="add: inline script source")
    sp.add_argument("--file", metavar="PATH", help="add: read the script from a file")
    sp.add_argument("--wrap", metavar="NAME",
                    help=f"add: a built-in recipe that logs calls via console "
                         f"({', '.join(WRAP_RECIPES)})")
    sp.add_argument("--id", metavar="ID", help="name this hook (remove ID; default auto)")
    sp.set_defaults(fn=cmd_hook)

    sp = sub.add_parser("client", parents=[jsonopt],
                        help="install the fast Go front-end (installs as `chromectl`, daemon-backed)")
    sp.add_argument("action", nargs="?", default="status",
                    choices=["install", "status", "uninstall"],
                    metavar="{install,status,uninstall}",
                    help="install | status | uninstall (default status)")
    sp.add_argument("--from", dest="from_", metavar="PATH",
                    help="install from a local file or dist dir instead of downloading")
    sp.add_argument("--build", action="store_true",
                    help="build from source with `go` instead of downloading")
    sp.set_defaults(fn=cmd_client)

    sp = sub.add_parser("setup", parents=[jsonopt],
                        help="setup wizard: browser, fast front-end, PATH, completion, agent "
                             "skill, daemon, and a test page")
    sp.add_argument("-y", "--yes", action="store_true",
                    help="take the suggested answer to every question (needed without a terminal)")
    sp.add_argument("--only", action="append", choices=SETUP_STEPS, metavar="STEP",
                    help=f"do only this step, repeatable ({', '.join(SETUP_STEPS)})")
    sp.add_argument("--skip", action="append", choices=SETUP_STEPS, metavar="STEP",
                    help="leave this step out, repeatable")
    sp.set_defaults(fn=_maintain("cmd_setup"))

    sp = sub.add_parser("doctor", parents=[jsonopt],
                        help="check the installation and say how to fix what is wrong")
    sp.add_argument("--browser", action="store_true",
                    help="also start a throwaway browser and load a page in it")
    sp.set_defaults(fn=_maintain("cmd_doctor"))

    sp = sub.add_parser("completion", parents=[jsonopt],
                        help="print the tab completion script for a shell")
    sp.add_argument("shell", nargs="?", choices=["bash", "zsh", "fish"],
                    help="bash | zsh | fish (default: from $SHELL)")
    sp.set_defaults(fn=_maintain("cmd_completion"))

    sp = sub.add_parser("upgrade", parents=[jsonopt],
                        help="install the latest release over this one")
    sp.add_argument("--check", action="store_true", help="only say whether there is a newer release")
    sp.add_argument("--to", metavar="X.Y.Z", help="install this release instead of the latest")
    sp.set_defaults(fn=_maintain("cmd_upgrade"))

    sp = sub.add_parser("uninstall", parents=[jsonopt],
                        help="remove chromectl and what setup added; profiles stay without --purge")
    sp.add_argument("-y", "--yes", action="store_true", help="do not ask")
    sp.add_argument("--purge", action="store_true",
                    help="also delete ~/.chromectl, with the browser profiles and their logins")
    sp.set_defaults(fn=_maintain("cmd_uninstall"))
    return p


def die(args, kind, message, hint="", extra=None, code=1):
    """Report a fatal error the way the caller asked for it, then exit non-zero.

    With --json the error is a JSON object on stdout, so an agent parsing stdout
    gets a value either way instead of an empty string plus red prose on stderr.
    """
    if getattr(args, "json", False):
        out_json(_error_payload(kind, message, extra))
    else:
        err.print(esc(f"{kind}: {message}" + (f"\n{hint}" if hint else "")))
    sys.exit(code)


def _error_payload(kind, message, extra=None):
    return {"ok": False, **(extra or {}), "error": {"kind": kind, "message": str(message)}}


def _error_kind(e):
    """The one mapping from an exception to an `error.kind`, for commands and `run` steps."""
    if isinstance(e, (UserError, dom.DomError)):
        return e.kind
    if isinstance(e, CDPTimeout):
        return "timeout"
    if isinstance(e, CDPError):
        return "cdp"
    if isinstance(e, (OSError, websocket.WebSocketException)):
        return "connection"
    return "error"


def _error_text(e):
    """str(e), plus the type for an exception nobody planned for."""
    return f"{type(e).__name__}: {e}" if _error_kind(e) == "error" and not isinstance(e, UserError) \
        else str(e)


class Parser(argparse.ArgumentParser):
    """argparse, except that a bad command line is an exception rather than an exit, so
    --json, the daemon and `run` can each report it in their own way."""

    def error(self, message):
        raise UsageError(message, self.format_usage())


def _normalize_at(tokens):
    """argparse takes `-1,10` for an option unless it is attached with `=`."""
    out = []
    i = 0
    while i < len(tokens):
        if (tokens[i] in ("--at", "--by", "--to") and i + 1 < len(tokens)
                and tokens[i + 1].startswith("-") and not tokens[i + 1].startswith("--")):
            out.append(tokens[i] + "=" + tokens[i + 1])
            i += 2
        else:
            out.append(tokens[i])
            i += 1
    return out


def parse_argv(argv, parser=None):
    """Parse a full command line. On a mistake: report it (as JSON if asked) and exit 2."""
    try:
        return (parser or build_parser()).parse_args(_normalize_at(list(argv)))
    except UsageError as e:
        wants_json = argparse.Namespace(json="--json" in argv)
        die(wants_json, e.kind, e, hint=e.usage.strip(), code=2)


def dispatch(args):
    """Resolve the instance, then run the command with the shared error mapping.

    Extracted from main() so the daemon runs commands through the exact same
    path — same -i resolution, same error.kind vocabulary — as the plain CLI.
    Errors funnel through die(), which prints per --json and raises SystemExit;
    callers decide what to do with that (main exits; the daemon captures it).
    """
    if getattr(args, "instance", None):        # -i NAME → that instance's host/port
        inst = _find_instance(args.instance)
        if not inst:
            die(args, "no-instance",
                f"no managed instance {args.instance!r} (see: chromectl instances)")
        args.host, args.port = inst.get("host", args.host), inst.get("port", args.port)
    if args.cmd == "capture" and not args.url and not args.attach:
        die(args, "bad-args", "capture needs a URL or --attach TARGET")
    try:
        args.fn(args)
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception as e:
        kind = _error_kind(e)
        if kind == "error" and not isinstance(e, UserError):   # a bug in chromectl: keep the evidence
            if not getattr(args, "json", False):
                raise
            import traceback
            traceback.print_exc()
        hint = (f"(is Chrome running with --remote-debugging-port={args.port}?)"
                if kind == "connection" else "")
        die(args, kind, _error_text(e), hint, getattr(e, "extra", None))


def main():
    args = parse_argv(sys.argv[1:])
    # Route to a running daemon when asked (--daemon / CHROMECTL_DAEMON), unless
    # this is a streaming/process-management command that must run locally.
    if getattr(args, "daemon", False) or os.environ.get("CHROMECTL_DAEMON"):
        from chromectl import daemon as _d
        # `buffer subscribe` is a client-side event stream — it must NOT route
        # into the daemon (it connects to the daemon and reads its stream).
        client_stream = args.cmd == "buffer" and getattr(args, "action", None) == "subscribe"
        if args.cmd not in _d.NON_ROUTABLE and not client_stream and _d.is_running():
            try:
                code = _d.route(sys.argv[1:])
            except UserError as e:
                die(args, e.kind, e)
            if code is not None:           # None: the daemon wants it run here
                sys.exit(code)
    try:
        dispatch(args)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
