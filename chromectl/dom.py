"""Native element engine: locate, act on and wait for elements over raw CDP.

Everything is keyed on ``backendNodeId`` (``nodeId``s die on every
``DOM.getDocument`` and navigation). Helper JavaScript runs only in an
isolated world named ``chromectl``, created fresh for each command, so the
page can neither see nor patch it and nothing is written into its DOM.
Input is real: ``Input.dispatchMouseEvent`` / ``Input.insertText``, which is
what widgets listening for mousedown/focus need (a bare ``el.click()`` from
``eval`` skips those).
"""
import queue
import sys
import time
import unicodedata

WORLD = "chromectl"
POLL = 0.1


class DomError(Exception):
    """An element could not be found or acted on. ``kind`` maps to the CLI error kind.
    ``extra`` is carried into the JSON next to ``error`` (e.g. ``expected``/``actual``)."""
    kind = "timeout"

    def __init__(self, msg, kind=None, **extra):
        super().__init__(msg)
        if kind:
            self.kind = kind
        self.extra = extra


class NotFound(DomError):
    kind = "not-found"


class JSError(DomError):
    kind = "bad-args"


# --------------------------------------------------------------------------
# page-side helpers (isolated world)
# --------------------------------------------------------------------------
JS_LIB = r"""
globalThis.__cx = (() => {
  function deepAll(root, sel) {
    const out = [...root.querySelectorAll(sel)];
    for (const el of root.querySelectorAll('*')) if (el.shadowRoot) out.push(...deepAll(el.shadowRoot, sel));
    return out;
  }
  function allElements(root) {
    const out = [];
    const walk = r => { for (const el of r.querySelectorAll('*')) { out.push(el); if (el.shadowRoot) walk(el.shadowRoot); } };
    walk(root);
    return out;
  }
  function visible(el) {
    if (!el || !el.isConnected || el.nodeType !== 1) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el);
    if (s.visibility === 'hidden' || s.display === 'none') return false;
    return el.checkVisibility ? el.checkVisibility() : true;
  }
  // same fold as Python's _fold: Turkish İ lower-cases to i + U+0307, drop the dot
  const norm = s => (s || '').replace(/\s+/g, ' ').trim().normalize('NFC').toLowerCase().replace(/\u0307/g, '');
  const SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'HEAD', 'TITLE']);
  function textOf(el, memo) {
    // textContent minus <script>/<style>/<template> bodies, through open shadow roots
    if (memo.has(el)) return memo.get(el);
    let t = '';
    const kids = el.shadowRoot ? [...el.shadowRoot.childNodes, ...el.childNodes] : el.childNodes;
    for (const n of kids) {
      if (n.nodeType === 3) t += n.nodeValue;
      else if (n.nodeType === 1 && !SKIP.has(n.tagName)) t += ' ' + textOf(n, memo) + ' ';
    }
    memo.set(el, t);
    return t;
  }
  function textMatches(needle) {
    needle = norm(needle);
    const memo = new Map();
    const hits = allElements(document).filter(el => !SKIP.has(el.tagName) && norm(textOf(el, memo)).includes(needle));
    const set = new Set(hits);
    // innermost: no child element (light or shadow) also matches
    return hits.filter(el => {
      for (const c of el.children) if (set.has(c)) return false;
      if (el.shadowRoot) for (const c of el.shadowRoot.children) if (set.has(c)) return false;
      return true;
    });
  }
  const pick = list => list.find(visible) || list[0] || null;
  return {
    bySelector: sel => pick(deepAll(document, sel)),
    byText: t => pick(textMatches(t)),
    anyVisibleSelector: sel => deepAll(document, sel).some(visible),
    anyVisibleText: t => textMatches(t).some(visible),
    visible,
  };
})();
"""

JS_STATE = r"""function() {
  const el = this;
  if (!el.isConnected) return {connected: false};
  const r = el.getBoundingClientRect(), s = getComputedStyle(el);
  const visible = r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'
                  && (el.checkVisibility ? el.checkVisibility() : true);
  const tag = el.tagName ? el.tagName.toLowerCase() : '';
  const disabled = el.disabled === true || el.getAttribute('aria-disabled') === 'true'
                   || (['input','select','textarea','button'].includes(tag) && !!el.closest('fieldset[disabled]'));
  const editable = (tag === 'input' && !el.readOnly) || (tag === 'textarea' && !el.readOnly)
                   || tag === 'select' || el.isContentEditable;
  return {connected: true, visible, enabled: !disabled, editable, tag, type: (el.type || '').toLowerCase()};
}"""

JS_CONTAINS = r"""function(hit) {
  for (let n = hit; n; n = n.parentNode || n.host) if (n === this) return true;
  return false;
}"""

JS_HIT = r"""function(x, y) {
  // What a real click at (x, y) would land on: elementFromPoint, drilled through open
  // shadow roots. (DOM.getNodeForLocation misreports hits on scrolled pages.)
  let el = document.elementFromPoint(x, y);
  while (el && el.shadowRoot) {
    const inner = el.shadowRoot.elementFromPoint(x, y);
    if (!inner || inner === el) break;
    el = inner;
  }
  for (let n = el; n; n = n.parentNode || n.host) if (n === this) return {ok: true};
  if (!el) return {ok: false, cover: 'nothing'};
  let d = el.tagName.toLowerCase();
  if (el.id) d += '#' + el.id;
  if (typeof el.className === 'string' && el.className.trim())
    d += '.' + el.className.trim().split(/\s+/).join('.');
  return {ok: false, cover: d};
}"""

JS_SELECT_ALL = r"""function() {
  this.focus();
  if (this.select) { try { this.select(); return; } catch (e) {} }
  if (this.isContentEditable) {
    const r = document.createRange(); r.selectNodeContents(this);
    const s = getSelection(); s.removeAllRanges(); s.addRange(r);
  }
}"""

JS_SELECT_OPTION = r"""function(want) {
  const w = String(want).trim();
  const opt = [...this.options].find(o => o.value === w) || [...this.options].find(o => o.label.trim() === w)
              || [...this.options].find(o => o.textContent.trim() === w);
  if (!opt) return null;
  this.value = opt.value;
  this.dispatchEvent(new Event('input', {bubbles: true}));
  this.dispatchEvent(new Event('change', {bubbles: true}));
  return opt.value;
}"""

JS_CHANGE = "function() { this.dispatchEvent(new Event('change', {bubbles: true})); }"

JS_SET_NATIVE = r"""function(value) {
  const desc = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
  if (desc && desc.set) desc.set.call(this, value); else this.value = value;
  this.dispatchEvent(new Event('input', {bubbles: true}));
  this.dispatchEvent(new Event('change', {bubbles: true}));
}"""

JS_READ_VALUE = r"""function() {
  if (!this.isConnected) return {ok: false, reason: 'detached'};
  const tag = (this.tagName || '').toLowerCase();
  let kind = 'value', value;
  if (tag === 'select' || tag === 'input' || tag === 'textarea') {
    value = this.value;
  } else if (this.isContentEditable) {
    kind = 'contenteditable';
    value = (this.innerText !== undefined ? this.innerText : this.textContent) || '';
  } else {
    return {ok: false, reason: 'not editable'};
  }
  const type = (this.type || '').toLowerCase();
  const cs = getComputedStyle(this);
  const r = this.getBoundingClientRect();
  const hidden_editor = tag === 'textarea' &&
      (parseFloat(cs.opacity) === 0 || r.width <= 2 || r.height <= 2
       || this.getAttribute('aria-hidden') === 'true');
  return {ok: true, value, kind, tag, password: tag === 'input' && type === 'password',
          hidden_editor};
}"""

JS_INPUT_HELPERS = r"""
  function cxDeepActive(doc) {
    let a = doc.activeElement;
    while (a && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement;
    return a;
  }
  function cxDesc(el) {
    if (!el) return 'nothing';
    const tag = (el.tagName || '').toLowerCase();
    return el.id ? tag + '#' + el.id : tag;
  }
  function cxEditable(el) {
    if (!el || el.nodeType !== 1) return false;
    const tag = (el.tagName || '').toLowerCase();
    if (tag === 'textarea') return !el.disabled && !el.readOnly;
    if (tag === 'input') {
      const t = (el.type || 'text').toLowerCase();
      const plain = ['checkbox', 'radio', 'button', 'submit', 'reset', 'file',
                     'image', 'range', 'color', 'hidden'];
      return !el.disabled && !el.readOnly && !plain.includes(t);
    }
    return !!el.isContentEditable;
  }
  function cxInChain(node, target) {
    for (let n = node; n; n = n.parentNode || n.host) if (n === target) return true;
    return false;
  }
"""

JS_ACTIVE_INFO = "function() {" + JS_INPUT_HELPERS + r"""
  const a = cxDeepActive(document);
  return {desc: cxDesc(a), editable: cxEditable(a)};
}"""

JS_FOCUS_SELECTOR = "function(sel) {" + JS_INPUT_HELPERS + r"""
  function deepAll(root, s) {
    const out = [...root.querySelectorAll(s)];
    for (const el of root.querySelectorAll('*'))
      if (el.shadowRoot) out.push(...deepAll(el.shadowRoot, s));
    return out;
  }
  function visible(el) {
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none';
  }
  const all = deepAll(document, sel);
  const el = all.find(visible) || all[0] || null;
  if (!el) return {notFound: true};
  try { el.focus(); } catch (e) {}
  const active = cxDeepActive(document);
  return {notFound: false, target: cxDesc(el), took: cxInChain(active, el),
          active: cxDesc(active), editable: cxEditable(active)};
}"""

JS_FOCUS_STATE = "function() {" + JS_INPUT_HELPERS + r"""
  const a = cxDeepActive(this.ownerDocument || document);
  return {took: cxInChain(a, this), active: cxDesc(a), editable: cxEditable(a)};
}"""


# --------------------------------------------------------------------------
# page handle
# --------------------------------------------------------------------------
class Page:
    """One command's view of a tab: an isolated world plus the domains it enabled."""

    def __init__(self, c):
        self.c = c
        self._ctx = None
        self._enabled = []

    # -- plumbing --
    def enable(self, domain):
        if domain not in self._enabled:
            self.c.call(f"{domain}.enable")
            self._enabled.append(domain)

    def close(self):
        # On a pooled connection (`run`, the daemon) the session outlives this command:
        # disabling e.g. Network there would wipe state other steps set on it, such as an
        # emulated throttle. Leave the domains on; connect() drains their events per step.
        if getattr(self.c, "_pooled", False):
            self._enabled = []
        for d in reversed(self._enabled):
            try:
                self.c.call(f"{d}.disable", timeout=5)
            except Exception:
                pass
        self._enabled = []
        try:
            self.c.call("Runtime.releaseObjectGroup", {"objectGroup": WORLD}, timeout=5)
        except Exception:
            pass

    def world(self):
        if self._ctx is None:
            frame = self.c.call("Page.getFrameTree")["frameTree"]["frame"]["id"]
            self._ctx = self.c.call("Page.createIsolatedWorld",
                                    {"frameId": frame, "worldName": WORLD})["executionContextId"]
            r = self.c.call("Runtime.evaluate", {"expression": JS_LIB + "; true",
                                                 "contextId": self._ctx})
            if "exceptionDetails" in r:
                raise DomError(_exc_text(r["exceptionDetails"]))
        return self._ctx

    def _retry(self, fn):
        """Run fn once; if the world died (a navigation), make a new one and retry once."""
        try:
            return fn()
        except Exception as e:
            msg = str(e).lower()
            if any(k in msg for k in ("context", "no node", "could not find node", "cannot find")):
                self._ctx = None
                return fn()
            raise

    def eval(self, expr, by_value=True, own_world=True):
        """Evaluate in our isolated world, or (own_world=False) in the page's: only that one
        has what the page's scripts defined, such as a custom element's properties."""
        def go():
            where = {"contextId": self.world()} if own_world else {}
            r = self.c.call("Runtime.evaluate", {"expression": expr, **where,
                                                 "returnByValue": by_value, "awaitPromise": True,
                                                 "objectGroup": WORLD})
            if "exceptionDetails" in r:
                raise JSError(_exc_text(r["exceptionDetails"]))
            return r["result"]
        res = self._retry(go)
        return res.get("value") if by_value else res

    def _object(self, backend_id):
        return self.c.call("DOM.resolveNode", {"backendNodeId": backend_id, "objectGroup": WORLD,
                                               "executionContextId": self.world()})["object"]["objectId"]

    def call_on(self, backend_id, fn_src, *args):
        """Call fn_src with `this` = the node. Args are plain values or ('node', backend_id)."""
        def go():
            oid = self._object(backend_id)
            argv = []
            for x in args:
                if isinstance(x, tuple) and x and x[0] == "node":
                    argv.append({"objectId": self._object(x[1])})
                else:
                    argv.append({"value": x})
            r = self.c.call("Runtime.callFunctionOn", {"functionDeclaration": fn_src, "objectId": oid,
                                                       "arguments": argv, "returnByValue": True,
                                                       "awaitPromise": True})
            if "exceptionDetails" in r:
                raise JSError(_exc_text(r["exceptionDetails"]))
            return r["result"].get("value")
        return self._retry(go)

    def backend_of(self, remote):
        """backendNodeId of a RemoteObject from eval(by_value=False), or None for null."""
        oid = remote.get("objectId")
        if not oid or remote.get("subtype") == "null":
            return None
        return self.c.call("DOM.describeNode", {"objectId": oid})["node"]["backendNodeId"]

    def url(self):
        try:
            return self.eval("location.href") or ""
        except Exception:
            return ""

    def events(self, until):
        """Yield CDP events until `until` (a time.time() deadline)."""
        while self.c.buf:
            yield self.c.buf.pop(0)
        while time.time() < until:
            try:
                m = self.c.q.get(timeout=max(0.02, min(0.2, until - time.time())))
            except queue.Empty:
                yield None
                continue
            if "__error__" in m:
                raise ConnectionError(m["__error__"])
            yield m


def _exc_text(ex):
    return (ex.get("exception") or {}).get("description") or ex.get("text", "javascript error")


def _fold(s):
    """Case-insensitive, whitespace-normalised form; Turkish İ folds to plain i."""
    s = unicodedata.normalize("NFC", " ".join((s or "").split())).casefold()
    return s.replace("̇", "")


# --------------------------------------------------------------------------
# locators
# --------------------------------------------------------------------------
class Locator:
    """A re-resolvable element query. ``find()`` returns a backendNodeId or None."""

    def __init__(self, pg, desc, find):
        self.pg, self.desc, self._find = pg, desc, find

    def find(self):
        return self._find()


def by_selector(pg, sel):
    import json as _j
    def find():
        return pg.backend_of(pg.eval(f"__cx.bySelector({_j.dumps(sel)})", by_value=False))
    return Locator(pg, f"selector {sel!r}", find)


def by_text(pg, text):
    import json as _j
    def find():
        return pg.backend_of(pg.eval(f"__cx.byText({_j.dumps(text)})", by_value=False))
    return Locator(pg, f"text {text!r}", find)


def role_matches(pg, role, name=None, exact=False):
    """Non-ignored AX nodes with this role (and name), in document order: [(backend_id, name)]."""
    pg.enable("DOM")
    pg.enable("Accessibility")
    root = pg.c.call("DOM.getDocument", {"depth": 0})["root"]["backendNodeId"]
    nodes = pg.c.call("Accessibility.queryAXTree", {"backendNodeId": root, "role": role},
                      timeout=30).get("nodes", [])
    out = []
    for n in nodes:
        if n.get("ignored") or not n.get("backendDOMNodeId"):
            continue
        nm = ((n.get("name") or {}).get("value")) or ""
        if name is not None:
            if exact:
                if " ".join(nm.split()) != " ".join(name.split()):
                    continue
            elif _fold(name) not in _fold(nm):
                continue
        props = {p["name"]: _ax_val(p.get("value")) for p in n.get("properties", [])}
        out.append((n["backendDOMNodeId"], nm, props))
    return out


def _has_box(pg, bid):
    try:
        return bool(_quad(pg, bid))
    except Exception:
        return False


def by_role(pg, role, name=None, exact=False, nth=None):
    def find():
        hits = role_matches(pg, role, name, exact)
        if nth is not None:
            return hits[nth][0] if nth < len(hits) else None
        for bid, _, _ in hits:
            if _has_box(pg, bid):
                return bid
        return hits[0][0] if hits else None
    return Locator(pg, f"role={role} name={name!r}", find)


def by_backend(pg, bid, desc):
    def find():
        try:
            st = pg.call_on(bid, "function(){return this.isConnected}")
        except Exception:
            return None
        return bid if st else None
    return Locator(pg, desc, find)


# --------------------------------------------------------------------------
# actions
# --------------------------------------------------------------------------
def _viewport(pg):
    try:
        vp = pg.c.call("Page.getLayoutMetrics").get("cssLayoutViewport", {})
        return vp.get("clientWidth") or None, vp.get("clientHeight") or None
    except Exception:
        return None, None


def _quad(pg, bid, clip=True):
    """Centre (x, y) of the first non-empty content quad — clipped to the viewport, so an
    element taller than the screen is clicked on its visible part — or None."""
    quads = pg.c.call("DOM.getContentQuads", {"backendNodeId": bid}).get("quads", [])
    vw, vh = _viewport(pg) if clip else (None, None)
    for q in quads:
        xs, ys = q[0::2], q[1::2]
        area = abs(sum(xs[i] * ys[(i + 1) % 4] - xs[(i + 1) % 4] * ys[i] for i in range(4))) / 2
        if area <= 0.5:
            continue
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        if vw and vh:
            x0, x1, y0, y1 = max(x0, 0), min(x1, vw), max(y0, 0), min(y1, vh)
            if x1 - x0 < 1 or y1 - y0 < 1:
                continue
        return ((x0 + x1) / 2, (y0 + y1) / 2)
    return None


def _actionable(pg, loc, deadline, *, enabled=True, hit_test=True, editable=False):
    """Poll until the element is attached, visible, enabled, stable, scrolled in and
    on top at its centre. Returns (backend_id, (x, y), state). Raises DomError."""
    pg.enable("DOM")
    why = "not found"
    last = None
    while True:
        try:
            bid = loc.find()
            if bid is None:
                why = "not found"
            else:
                st = pg.call_on(bid, JS_STATE)
                if not st or not st.get("connected"):
                    why = "detached"
                elif not st["visible"]:
                    why = "not visible"
                elif enabled and not st["enabled"]:
                    why = "disabled"
                elif editable and not st["editable"]:
                    raise DomError(f"{loc.desc} is not editable (<{st['tag']}>)", "bad-args")
                else:
                    try:
                        pg.c.call("DOM.scrollIntoViewIfNeeded", {"backendNodeId": bid})
                    except Exception:
                        pass
                    aim = _own_row(pg, bid)   # an expanded treeitem: its row, not its children
                    pt = _quad(pg, aim)
                    if pt is None:
                        why = "not visible"
                        last = None
                    elif last is None or abs(pt[0] - last[0]) >= 1 or abs(pt[1] - last[1]) >= 1:
                        last = pt          # moved since the last poll: not stable yet
                        why = "not stable (moving)"
                    elif not hit_test:
                        return bid, pt, st
                    else:
                        hit = pg.call_on(aim, JS_HIT, pt[0], pt[1])
                        if hit.get("ok"):
                            return bid, pt, st
                        # it stood still; keep `last` so the next poll re-tests the hit
                        # instead of reporting a phantom "moving"
                        why = f"obscured by <{hit.get('cover') or 'nothing'}>"
        except JSError:
            raise
        except DomError:
            raise
        except Exception as e:          # node vanished mid-check, context swapped, ...
            why = f"unstable ({str(e)[:60]})"
            last = None
        if time.time() >= deadline:
            raise DomError(why)
        time.sleep(0.05 if why.startswith("not stable") else POLL)


JS_OWN_ROW = r"""function() {
  // A container widget (an expanded treeitem/menuitem) holds its children's list inside
  // it, so its centre can sit on a child. Aim at its own row: the first child element
  // that is not the nested group/menu.
  const nested = [...this.children].some(c => ['group', 'menu', 'tree'].includes(c.getAttribute('role')));
  if (!nested) return this;
  return [...this.children].find(c => !['group', 'menu', 'tree'].includes(c.getAttribute('role'))
                                      && c.getBoundingClientRect().height > 0) || this;
}"""


def _own_row(pg, bid):
    try:
        oid = pg._object(bid)
        r = pg.c.call("Runtime.callFunctionOn", {"functionDeclaration": JS_OWN_ROW, "objectId": oid,
                                                 "objectGroup": WORLD})
        row = pg.backend_of(r.get("result", {}))
        return row or bid
    except Exception:
        return bid


def _mouse(pg, typ, x, y, **kw):
    pg.c.call("Input.dispatchMouseEvent", {"type": typ, "x": x, "y": y, **kw})


def click(pg, loc, timeout_ms):
    _, (x, y), _ = _actionable(pg, loc, time.time() + timeout_ms / 1000)
    _mouse(pg, "mouseMoved", x, y)
    _mouse(pg, "mousePressed", x, y, button="left", buttons=1, clickCount=1)
    _mouse(pg, "mouseReleased", x, y, button="left", buttons=0, clickCount=1)


def hover(pg, loc, timeout_ms):
    _, (x, y), _ = _actionable(pg, loc, time.time() + timeout_ms / 1000, enabled=False)
    _mouse(pg, "mouseMoved", x, y)


SPECIAL_INPUT_TYPES = ("date", "time", "datetime-local", "month", "week", "range", "color")
NON_TEXT_INPUT_TYPES = ("checkbox", "radio", "file", "button", "submit", "reset", "image", "hidden")
VERIFY_POLL = 0.3


def active_info(pg):
    """What has focus now, through open shadow roots: {desc, editable}."""
    return pg.eval("(" + JS_ACTIVE_INFO + ")()") or {"desc": "nothing", "editable": False}


def focus_selector(pg, selector):
    """Focus the (visible) element a CSS selector names, also across open shadow roots.
    Returns {notFound, target, took, active, editable}; raises NotFound when absent."""
    import json as _j
    info = pg.eval("(" + JS_FOCUS_SELECTOR + ")(" + _j.dumps(selector) + ")")
    if not info or info.get("notFound"):
        raise NotFound(f"selector not found: {selector}")
    return info


def _focus_state(pg, bid):
    try:
        return pg.call_on(bid, JS_FOCUS_STATE) or {}
    except Exception:
        return None


def _focus_failed(loc, fs, expected, actual=""):
    where = (fs or {}).get("active") or "another element"
    return DomError(f"fill target {loc.desc} did not take the focus: {where} has it",
                    "mismatch", expected=expected, actual=actual)


def _norm_editable_text(s):
    s = (s or "").replace("\r\n", "\n").replace("\r", "\n")
    for ch in ("\u200b", "\u200c", "\u200d", "\ufeff"):
        s = s.replace(ch, "")
    return " ".join(s.replace("\u00a0", " ").split())


def _norm_textarea(s):
    return (s or "").replace("\r\n", "\n").replace("\r", "\n")


def _compare_values(expected, actual, info):
    if info.get("kind") == "contenteditable":
        return _norm_editable_text(expected), _norm_editable_text(actual)
    if info.get("tag") == "textarea":
        return _norm_textarea(expected), _norm_textarea(actual)
    return expected, actual


def _check_focus_after(pg, loc, expected):
    """The target may have been replaced during the fill: re-find it and require that it
    (or something inside it) still has focus. Returns the current backend id, or None
    when the target can no longer be found/read."""
    bid = loc.find()
    if bid is None:
        return None
    fs = _focus_state(pg, bid)
    if fs is None:
        return None
    if not fs.get("took"):
        actual = ""
        try:
            info = pg.call_on(bid, JS_READ_VALUE)
            if info and info.get("ok"):
                actual = info.get("value") or ""
        except Exception:
            pass
        raise DomError(f"focus moved during fill of {loc.desc}: "
                       f"{fs.get('active') or 'another element'} has it",
                       "mismatch", expected=expected, actual=actual)
    return bid


def _read_back(pg, loc, expected, timeout_ms):
    """Read the field back after input events settle (a framework may re-render it),
    re-finding it through the locator when the page replaced the node. Raises mismatch
    with expected/actual; returns {verified: false} when nothing can be read."""
    deadline = time.time() + VERIFY_POLL
    last = None
    while True:
        bid = loc.find()
        info = None
        if bid is not None:
            try:
                info = pg.call_on(bid, JS_READ_VALUE)
            except Exception:
                info = None
        if info and info.get("ok"):
            actual = info.get("value") or ""
            exp_cmp, act_cmp = _compare_values(expected, actual, info)
            last = (exp_cmp, act_cmp, info)
            if act_cmp == exp_cmp:
                return {"verified": True, "actual": act_cmp,
                        "password": bool(info.get("password"))}
        if time.time() >= deadline:
            break
        time.sleep(0.03)
    if last is None:
        return {"verified": False}
    exp_cmp, act_cmp, info = last
    if info.get("hidden_editor"):
        return {"verified": False, "actual": act_cmp}
    if info.get("password"):
        msg = (f"fill mismatch on {loc.desc}: expected {len(exp_cmp)} characters, "
               f"got {len(act_cmp)} characters")
    else:
        msg = f"fill mismatch on {loc.desc}: expected {exp_cmp!r}, got {act_cmp!r}"
    raise DomError(msg, "mismatch", expected=exp_cmp, actual=act_cmp)


def fill(pg, loc, value, timeout_ms):
    deadline = time.time() + timeout_ms / 1000
    bid, _, st = _actionable(pg, loc, deadline, hit_test=False, editable=True)
    tag, typ = st["tag"], st["type"]
    if tag == "input" and typ in NON_TEXT_INPUT_TYPES:
        raise DomError(f"cannot fill an <input type={typ}> ({loc.desc})", "bad-args")
    try:
        pg.c.call("DOM.focus", {"backendNodeId": bid})
    except Exception:
        pass
    fs = _focus_state(pg, bid)
    if not fs or not fs.get("took"):
        raise _focus_failed(loc, fs, value)
    if tag == "select":
        chosen = pg.call_on(bid, JS_SELECT_OPTION, value)
        if chosen is None:
            raise DomError(f"no option {value!r} in {loc.desc}", "not-found")
        if _check_focus_after(pg, loc, chosen) is None:
            return {"verified": False}
        return _read_back(pg, loc, chosen, timeout_ms)
    if tag == "input" and typ in SPECIAL_INPUT_TYPES:
        pg.call_on(bid, JS_SET_NATIVE, value)
        if _check_focus_after(pg, loc, value) is None:
            return {"verified": False}
        return _read_back(pg, loc, value, timeout_ms)
    pg.call_on(bid, JS_SELECT_ALL)
    # Editors such as Monaco keep the document outside their hidden textarea: a DOM
    # selection only reaches the window in it, so also send the real select-all chord.
    key(pg, "Mod+A")
    if value:
        pg.c.call("Input.insertText", {"text": value})
    else:
        key(pg, "Delete")
    try:
        pg.call_on(bid, JS_CHANGE)
    except Exception:
        pass
    if _check_focus_after(pg, loc, value) is None:
        return {"verified": False}
    return _read_back(pg, loc, value, timeout_ms)


VALID_KEYS = ("single characters, F1-F12, Enter, Tab, Escape, Backspace, Delete, Insert, "
              "Space, ArrowUp, ArrowDown, ArrowLeft, ArrowRight, Home, End, PageUp, PageDown; "
              "modifiers: Mod, Ctrl, Shift, Alt, Meta")

NAMED_KEYS = {
    "Enter": ("Enter", "Enter", 13, "\r"), "Tab": ("Tab", "Tab", 9, "\t"),
    "Escape": ("Escape", "Escape", 27, ""), "Backspace": ("Backspace", "Backspace", 8, ""),
    "Delete": ("Delete", "Delete", 46, ""), "Insert": ("Insert", "Insert", 45, ""),
    "Space": (" ", "Space", 32, " "),
    "ArrowUp": ("ArrowUp", "ArrowUp", 38, ""), "ArrowDown": ("ArrowDown", "ArrowDown", 40, ""),
    "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37, ""), "ArrowRight": ("ArrowRight", "ArrowRight", 39, ""),
    "Home": ("Home", "Home", 36, ""), "End": ("End", "End", 35, ""),
    "PageUp": ("PageUp", "PageUp", 33, ""), "PageDown": ("PageDown", "PageDown", 34, ""),
}
for _i in range(1, 13):
    NAMED_KEYS[f"F{_i}"] = (f"F{_i}", f"F{_i}", 111 + _i, "")

PUNCT_KEYS = {
    "-": ("Minus", 189, False), "=": ("Equal", 187, False),
    "[": ("BracketLeft", 219, False), "]": ("BracketRight", 221, False),
    "\\": ("Backslash", 220, False), ";": ("Semicolon", 186, False),
    "'": ("Quote", 222, False), ",": ("Comma", 188, False),
    ".": ("Period", 190, False), "/": ("Slash", 191, False),
    "`": ("Backquote", 192, False), " ": ("Space", 32, False),
    "!": ("Digit1", 49, True), "@": ("Digit2", 50, True), "#": ("Digit3", 51, True),
    "$": ("Digit4", 52, True), "%": ("Digit5", 53, True), "^": ("Digit6", 54, True),
    "&": ("Digit7", 55, True), "*": ("Digit8", 56, True), "(": ("Digit9", 57, True),
    ")": ("Digit0", 48, True), "_": ("Minus", 189, True), "+": ("Equal", 187, True),
    "{": ("BracketLeft", 219, True), "}": ("BracketRight", 221, True),
    "|": ("Backslash", 220, True), ":": ("Semicolon", 186, True),
    '"': ("Quote", 222, True), "<": ("Comma", 188, True), ">": ("Period", 190, True),
    "?": ("Slash", 191, True), "~": ("Backquote", 192, True),
}
MOD_BITS = {"Alt": 1, "Control": 2, "Meta": 4, "Shift": 8}
_EVENT_MODS = {"Alt", "Control", "Meta"}
SHIFTED_DIGITS = {"1": "!", "2": "@", "3": "#", "4": "$", "5": "%",
                  "6": "^", "7": "&", "8": "*", "9": "(", "0": ")"}


def _parse_key(spec):
    if not isinstance(spec, str) or not spec:
        raise DomError(f"unknown key {spec!r} (valid: {VALID_KEYS})", "bad-args")
    if spec == "+":
        mods, name = [], "+"
    elif spec.endswith("++"):
        mods = spec[:-2].split("+") if len(spec) > 2 else []
        name = "+"
    else:
        parts = spec.split("+")
        mods, name = parts[:-1], parts[-1]
    resolved = []
    for m in mods:
        if m == "Mod":
            m = "Meta" if sys.platform == "darwin" else "Control"
        elif m in ("Ctrl", "Control"):
            m = "Control"
        elif m in ("Cmd", "Command"):
            m = "Meta"
        elif m not in MOD_BITS:
            raise DomError(f"unknown key {spec!r}: {m!r} is not a modifier "
                           f"(valid: {VALID_KEYS})", "bad-args")
        if m not in resolved:
            resolved.append(m)
    if not name:
        raise DomError(f"unknown key {spec!r} (valid: {VALID_KEYS})", "bad-args")
    return resolved, name


def _mac_commands(modset, name):
    """Editing commands macOS needs on the key event (a synthetic Cmd+A selects nothing)."""
    if sys.platform != "darwin" or "Meta" not in modset:
        return None
    if modset & (_EVENT_MODS - {"Meta"}):
        return None
    low = name.lower()
    shift = "Shift" in modset
    if low == "a" and not shift:
        return ["selectAll"]
    if low == "c" and not shift:
        return ["copy"]
    if low == "x" and not shift:
        return ["cut"]
    if low == "v" and not shift:
        return ["paste"]
    if low == "z":
        return ["redo"] if shift else ["undo"]
    return None


def key(pg, spec):
    """Press one key or chord (`Shift+Tab`, `Mod+K`, `Ctrl+Shift+P`, `F2`, `+`, ...).
    Raises DomError(`bad-args`) for an unknown name, listing the valid ones."""
    mods, name = _parse_key(spec)
    modset = set(mods)
    derived_shift = False
    if name in NAMED_KEYS:
        key_name, code, vk, natural = NAMED_KEYS[name]
    elif len(name) == 1:
        ch = name
        key_name = ch
        if "a" <= ch <= "z" or "A" <= ch <= "Z":
            code, vk = "Key" + ch.upper(), ord(ch.upper())
            if ch.isupper():
                if not mods:
                    derived_shift = True
                elif "Shift" not in modset:
                    key_name = ch.lower()
            elif "Shift" in modset:
                key_name = ch.upper()
            natural = key_name
        elif "0" <= ch <= "9":
            code, vk, natural = "Digit" + ch, ord(ch), ch
            if "Shift" in modset:
                key_name = natural = SHIFTED_DIGITS[ch]
        elif ch in PUNCT_KEYS:
            code, vk, need_shift = PUNCT_KEYS[ch]
            if need_shift and not mods:
                derived_shift = True
            natural = ch
        else:
            code, vk, natural = "", 0, ch
    else:
        raise DomError(f"unknown key {spec!r} (valid: {VALID_KEYS})", "bad-args")
    bits = sum(MOD_BITS[m] for m in modset) | (MOD_BITS["Shift"] if derived_shift else 0)
    text = "" if (modset & _EVENT_MODS) else natural
    if name in NAMED_KEYS and "Shift" in modset:
        text = ""
    commands = _mac_commands(modset, name)
    down = {"type": "keyDown" if text else "rawKeyDown", "key": key_name, "code": code,
            "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": bits}
    if text:
        down["text"] = text
    if commands:
        down["commands"] = commands
    pg.c.call("Input.dispatchKeyEvent", down)
    up = {"type": "keyUp", "key": key_name, "code": code,
          "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": bits}
    pg.c.call("Input.dispatchKeyEvent", up)


def press_enter(pg, loc, timeout_ms=5000):
    bid, _, _ = _actionable(pg, loc, time.time() + timeout_ms / 1000, enabled=False, hit_test=False)
    pg.c.call("DOM.focus", {"backendNodeId": bid})
    key(pg, "Enter")


# --------------------------------------------------------------------------
# waits
# --------------------------------------------------------------------------
def _poll(pred, timeout_ms, what):
    deadline = time.time() + timeout_ms / 1000
    while True:
        try:
            if pred():
                return
        except JSError:
            raise
        except Exception:
            pass                        # mid-navigation; try again
        if time.time() >= deadline:
            raise DomError(f"timeout waiting for {what}")
        time.sleep(POLL)


def wait_selector(pg, sel, gone, timeout_ms):
    import json as _j
    expr = f"__cx.anyVisibleSelector({_j.dumps(sel)})"
    _poll(lambda: bool(pg.eval(expr)) != gone, timeout_ms,
          f"selector {sel!r}" + (" gone" if gone else ""))


def wait_text(pg, text, gone, timeout_ms):
    import json as _j
    expr = f"__cx.anyVisibleText({_j.dumps(text)})"
    _poll(lambda: bool(pg.eval(expr)) != gone, timeout_ms,
          f"text {text!r}" + (" gone" if gone else ""))


def wait_url(pg, sub, timeout_ms):
    _poll(lambda: sub in pg.url(), timeout_ms, f"url ~ {sub!r}")


class NetworkTracker:
    """Counts in-flight requests from Network events. Enable *before* navigating."""

    IGNORE = {"WebSocket", "EventSource"}

    def __init__(self, pg):
        self.pg = pg
        pg.enable("Network")
        self.inflight = set()
        self.last = time.time()

    def feed(self, m):
        meth = m.get("method", "")
        if not meth.startswith("Network."):
            return
        p = m.get("params", {})
        rid = p.get("requestId")
        if meth == "Network.requestWillBeSent":
            if p.get("type") not in self.IGNORE:
                self.inflight.add(rid)
            self.last = time.time()
        elif meth in ("Network.loadingFinished", "Network.loadingFailed"):
            self.inflight.discard(rid)     # an id we never saw start still counts as activity
            self.last = time.time()
        elif meth == "Network.responseReceived":
            self.last = time.time()

    def idle(self, idle_ms):
        return not self.inflight and (time.time() - self.last) * 1000 >= idle_ms


def wait_network_idle(pg, timeout_ms, idle_ms=500, tracker=None, on_event=None):
    tr = tracker or NetworkTracker(pg)
    deadline = time.time() + timeout_ms / 1000
    for m in pg.events(deadline):
        if m is not None:
            tr.feed(m)
            if on_event:
                on_event(m)
        if tr.idle(idle_ms):
            return
    if not tr.idle(idle_ms):
        raise DomError(f"timeout waiting for network idle ({len(tr.inflight)} request(s) in flight)")


# --------------------------------------------------------------------------
# legacy CSS snapshot (kept as the phase-1 parity path)
# --------------------------------------------------------------------------
SNAPSHOT_JS = r"""(() => {
  function cssPath(el){
    if(el.id) return '#'+CSS.escape(el.id);
    const parts=[];
    while(el && el.nodeType===1 && el!==document.body){
      let sel=el.nodeName.toLowerCase();
      const p=el.parentNode;
      if(p){const sibs=Array.from(p.children).filter(c=>c.nodeName===el.nodeName);
        if(sibs.length>1) sel+=':nth-of-type('+(sibs.indexOf(el)+1)+')';}
      parts.unshift(sel); el=el.parentNode;
    }
    return parts.length ? ('body > '+parts.join(' > ')) : 'body';
  }
  const sel='a[href],button,input:not([type=hidden]),select,textarea,[role=button],[role=link],[role=tab],[role=menuitem],[contenteditable=""],[onclick]';
  const roleMap={A:'link',BUTTON:'button',INPUT:'textbox',SELECT:'combobox',TEXTAREA:'textbox'};
  const seen=new Set(), out=[];
  for(const e of document.querySelectorAll(sel)){
    const r=e.getBoundingClientRect(), s=getComputedStyle(e);
    if(r.width<=0||r.height<=0||s.visibility==='hidden'||s.display==='none') continue;
    const role=e.getAttribute('role')||roleMap[e.nodeName]||e.nodeName.toLowerCase();
    const name=(e.getAttribute('aria-label')||e.innerText||e.value||e.placeholder||e.getAttribute('title')||'')
      .replace(/\s+/g,' ').trim().slice(0,70);
    const path=cssPath(e);
    if(seen.has(path)) continue; seen.add(path);
    out.push({role, name, selector: path});
    if(out.length>=200) break;
  }
  return out;
})()"""


def css_snapshot(pg):
    return pg.eval(SNAPSHOT_JS) or []


# --------------------------------------------------------------------------
# accessibility-tree snapshot
# --------------------------------------------------------------------------
INTERACTIVE = {
    "button", "link", "textbox", "searchbox", "combobox", "listbox", "option", "checkbox",
    "radio", "switch", "slider", "spinbutton", "tab", "menuitem", "menuitemcheckbox",
    "menuitemradio", "treeitem", "gridcell", "columnheader", "textField", "TextField",
}
NOT_TARGETS = {"RootWebArea", "WebArea", "Iframe", "IframePresentational", "row", "rowgroup",
               "grid", "tree", "treegrid", "menu", "menubar", "tablist", "listbox", "group",
               "dialog", "main", "navigation"}
STATE_KEYS = ("expanded", "checked", "selected", "disabled", "pressed", "level", "required")
CLICKABLE = "generic-clickable"


def _ax_val(v):
    return v.get("value") if isinstance(v, dict) else v


NATIVE = {"A", "BUTTON", "INPUT", "SELECT", "TEXTAREA", "SUMMARY"}


def _must_cover(docs):
    """Backend ids the AX tree should contain before we trust it: laid-out, visible native
    controls and elements with an interactive ARIA role, from the DOM snapshot."""
    want = set()
    for d in docs:
        for i in d["box"]:
            if d["type"][i] != 1:
                continue
            b = d["box"][i]
            if b[2] <= 0 or b[3] <= 0 or d["vis"].get(i) in ("hidden", "collapse"):
                continue
            if d["name"][i] in NATIVE or d["attrs"][i].get("role") in INTERACTIVE:
                want.add(d["backend"][i])
    return want


def _ax_nodes(pg, must=(), settle_s=3.0):
    """Non-ignored AX nodes of the main frame and its same-process child frames.

    The first Accessibility.enable on a renderer serves a stale tree for up to ~1s while
    Chrome builds its AX cache, so poll until every id in `must` is present — or Chrome
    says it is ignored (see _is_ignored)."""
    deadline = time.time() + settle_s
    waiting = set(must)
    while True:
        nodes = _ax_fetch(pg)
        waiting -= {n.get("backendDOMNodeId") for n in nodes}
        while waiting and time.time() < deadline:
            bid = next(iter(waiting))
            if not _is_ignored(pg, bid):
                break
            waiting.discard(bid)
        if not waiting or time.time() >= deadline:
            return [n for n in nodes if not n.get("ignored")]
        time.sleep(0.1)


def _is_ignored(pg, backend_id):
    """Is this element out of the accessibility tree as the page stands now?

    The full tree leaves these out without a word: inert, aria-hidden, a presentational
    role, content-visibility, an <a> without href. Asked about the one node, Chrome
    answers `ignored`. The page may change that later, as it may change anything; waiting
    for it made every snapshot of such a page 3 s slower."""
    try:
        nodes = pg.c.call("Accessibility.getPartialAXTree",
                          {"backendNodeId": backend_id, "fetchRelatives": False}).get("nodes", [])
    except (ConnectionError, TimeoutError):
        raise
    except Exception:
        return True                     # the node is gone
    return bool(nodes and nodes[0].get("ignored"))


def _ax_fetch(pg):
    pg.enable("Accessibility")
    nodes = list(pg.c.call("Accessibility.getFullAXTree", timeout=60).get("nodes", []))
    try:
        tree = pg.c.call("Page.getFrameTree")["frameTree"]
        stack = list(tree.get("childFrames", []))
        while stack:
            f = stack.pop()
            stack.extend(f.get("childFrames", []))
            try:
                nodes += pg.c.call("Accessibility.getFullAXTree", {"frameId": f["frame"]["id"]},
                                   timeout=30).get("nodes", [])
            except Exception:
                pass                    # out-of-process frame: needs its own session
    except Exception:
        pass
    return nodes


def _dom_snapshot(pg):
    """One DOMSnapshot call → per-backend-id layout info plus the tree to walk."""
    r = pg.c.call("DOMSnapshot.captureSnapshot",
                  {"computedStyles": ["cursor", "visibility", "display"]}, timeout=60)
    strings = r["strings"]
    S = lambda i: strings[i] if isinstance(i, int) and i >= 0 else ""
    docs = []
    for di, d in enumerate(r["documents"]):
        n = d["nodes"]
        count = len(n["backendNodeId"])
        clickable = set(n.get("isClickable", {}).get("index", []))
        lay = d["layout"]
        box, cursor, vis = {}, {}, {}
        for li, ni in enumerate(lay["nodeIndex"]):
            b = lay["bounds"][li]
            st = lay["styles"][li]
            box[ni] = b
            cursor[ni] = S(st[0]) if len(st) > 0 else ""
            vis[ni] = S(st[1]) if len(st) > 1 else ""
        attrs = []
        for a in n.get("attributes", [[]] * count):
            attrs.append({S(a[i]): S(a[i + 1]) for i in range(0, len(a) - 1, 2)})
        docs.append({
            "i": di, "count": count, "parent": n["parentIndex"], "type": n["nodeType"],
            "name": [S(x) for x in n["nodeName"]], "value": n.get("nodeValue", []),
            "backend": n["backendNodeId"], "attrs": attrs, "clickable": clickable,
            "box": box, "cursor": cursor, "vis": vis, "S": S,
            "framed": set(n.get("contentDocumentIndex", {}).get("index", [])),
            "scroll": (d.get("scrollOffsetX", 0), d.get("scrollOffsetY", 0)),
        })
    return docs


def _css_path(doc, i):
    parts = []
    while i is not None and i >= 0:
        nm = doc["name"][i].lower()
        if doc["type"][i] != 1 or nm in ("html", "body"):
            break
        a = doc["attrs"][i]
        if a.get("id"):
            parts.insert(0, "#" + a["id"])
            return " > ".join(parts)
        p = doc["parent"][i]
        sibs = [j for j in doc["children"].get(p, []) if doc["name"][j] == doc["name"][i]]
        parts.insert(0, nm + (f":nth-of-type({sibs.index(i) + 1})" if len(sibs) > 1 else ""))
        i = p
    return ("body > " + " > ".join(parts)) if parts else "body"


CANVAS_MIN_AREA = 100_000               # CSS px²; a sparkline or an icon is not worth a warning
FRAME_MIN = (20, 10)                    # smaller is a tracking pixel, not content


def _unreadable(pg, docs):
    """What the page shows that a snapshot cannot list: `[{kind, width, height, …}]`.

    A canvas is pixels. A frame without its document in the DOM snapshot runs in another
    process; its `frameId` is also its id in `list`, where it can be driven as a target."""
    out = []
    for d in docs:
        for i, b in d["box"].items():
            name = d["name"][i]
            if name not in ("CANVAS", "IFRAME", "FRAME") or d["vis"].get(i) in ("hidden", "collapse"):
                continue
            size = {"width": round(b[2]), "height": round(b[3])}
            if name == "CANVAS":
                item = {"kind": "canvas", **size}
                if b[2] * b[3] >= CANVAS_MIN_AREA and item not in out:   # layers of one drawing
                    out.append(item)
            elif i not in d["framed"] and b[2] >= FRAME_MIN[0] and b[3] >= FRAME_MIN[1]:
                try:
                    node = pg.c.call("DOM.describeNode", {"backendNodeId": d["backend"][i]})["node"]
                except (ConnectionError, TimeoutError):
                    raise
                except Exception:
                    continue            # removed since the DOM snapshot
                out.append({"kind": "frame", **size, "frameId": node.get("frameId"),
                            "url": d["attrs"][i].get("src", "")})
    return out


def snapshot(pg, max_n=200):
    """(elements, total, unreadable). Elements: from the AX tree, plus pointer/click-listener
    elements with no interactive role, in document order, at most `max_n` of `total`. Each:
    role, name, value, states, backendNodeId, selector (informational), inViewport, nth
    (among equal role+name in the AX tree). For `unreadable` see _unreadable."""
    docs = _dom_snapshot(pg)
    ax = _ax_nodes(pg, _must_cover(docs))
    by_backend = {}
    nth_count = {}
    for n in ax:
        bid = n.get("backendDOMNodeId")
        if not bid:
            continue
        role = _ax_val(n.get("role")) or ""
        name = " ".join((_ax_val(n.get("name")) or "").split())
        props = {p["name"]: _ax_val(p.get("value")) for p in n.get("properties", [])}
        key = (role, name)
        nth = nth_count.get(key, 0)
        nth_count[key] = nth + 1
        by_backend[bid] = {"role": role, "name": name, "value": _ax_val(n.get("value")),
                           "props": props, "nth": nth}
    try:
        vp = pg.c.call("Page.getLayoutMetrics").get("cssLayoutViewport", {})
        vw, vh = vp.get("clientWidth", 0), vp.get("clientHeight", 0)
    except Exception:
        vw = vh = 0

    picked = []
    for doc in docs:
        children = {}
        for i, p in enumerate(doc["parent"]):
            children.setdefault(p, []).append(i)
        doc["children"] = children
        main_doc = doc["i"] == 0
        cand = {}          # node index -> source ("ax" | "click")
        for i in range(doc["count"]):
            if doc["type"][i] != 1 or i not in doc["box"]:
                continue
            b = doc["box"][i]
            if b[2] <= 0 or b[3] <= 0 or doc["vis"].get(i) == "hidden":
                continue
            info = by_backend.get(doc["backend"][i])
            if info and info["role"] not in NOT_TARGETS and (
                    info["role"] in INTERACTIVE or info["props"].get("focusable")):
                cand[i] = "ax"
                continue
            nm = doc["name"][i]
            if nm in ("HTML", "BODY"):
                continue
            p = doc["parent"][i]
            pointer = doc["cursor"].get(i) == "pointer" and doc["cursor"].get(p) != "pointer"
            if pointer or i in doc["clickable"]:
                cand[i] = "click-pointer" if pointer else "click"
        # an element that holds other candidates is a container (a delegating React root,
        # a tree whose items are listed): keep the items, drop the container — unless it is
        # a real AX widget. Likewise drop click-only nodes inside an AX widget (MUI's
        # div.MuiTreeItem-content inside li[role=treeitem]).
        has_desc, in_ax = set(), set()
        for i in cand:
            p = doc["parent"][i]
            while p is not None and p >= 0:
                has_desc.add(p)
                if cand.get(p) == "ax":
                    in_ax.add(i)
                p = doc["parent"][p]
        sx, sy = doc["scroll"]
        for i, src in cand.items():
            if src != "ax" and (i in has_desc or i in in_ax):
                continue
            bid = doc["backend"][i]
            info = by_backend.get(bid)
            b = doc["box"][i]
            if src == "ax":
                role, name, nth = info["role"], info["name"], info["nth"]
                props, value = info["props"], info["value"]
            else:
                role, props, value, nth = CLICKABLE, {}, None, None
                name = (info or {}).get("name") or _node_text(doc, i)
            states = {}
            for k in STATE_KEYS:
                v = props.get(k)
                if v is None or (k in ("disabled", "required") and not v):
                    continue
                if v in ("true", "false"):
                    v = v == "true"
                states[k] = v
            in_vp = bool(main_doc and vw and b[1] + b[3] > sy and b[1] < sy + vh
                         and b[0] + b[2] > sx and b[0] < sx + vw)
            in_main = _under(doc, i, lambda j: doc["name"][j] == "MAIN" or doc["attrs"][j].get("role") == "main")
            entry = {"role": role, "name": (name or "")[:70], "value": value, "states": states,
                     "backendNodeId": bid, "selector": _css_path(doc, i), "inViewport": in_vp,
                     "nth": nth, "_main": in_main}
            if name and len(name) > 70:
                entry["nameFull"] = name          # the ref fallback matches the whole name
            if not main_doc:
                entry["frame"] = True             # inside an iframe: not actionable by ref
            picked.append(((doc["i"], i), entry))
    picked.sort(key=lambda x: x[0])
    els = [e for _, e in picked]
    total = len(els)
    if max_n and total > max_n:
        rank = lambda e: 0 if e["inViewport"] else (1 if e["_main"] else 2)
        keep = sorted(range(len(els)), key=lambda k: (rank(els[k]), k))[:max_n]
        els = [els[k] for k in sorted(keep)]
    for k, e in enumerate(els):
        e.pop("_main", None)
        e["ref"] = k
    return els, total, _unreadable(pg, docs)


def _under(doc, i, pred):
    p = doc["parent"][i]
    while p is not None and p >= 0:
        if pred(p):
            return True
        p = doc["parent"][p]
    return False


def _node_text(doc, i, limit=70):
    out = []
    stack = list(reversed(doc["children"].get(i, [])))
    while stack and sum(len(x) for x in out) < limit * 2:
        j = stack.pop()
        if doc["type"][j] == 3:
            out.append(doc["S"](doc["value"][j]))
        elif doc["name"][j] not in ("SCRIPT", "STYLE"):
            stack.extend(reversed(doc["children"].get(j, [])))
    return " ".join(" ".join(out).split())[:limit]


def ref_locator(pg, entry, label):
    """A Locator for a saved snapshot entry: the original node when it still exists,
    else its role+exact name (+nth). Returns (locator, refound). Raises NotFound."""
    if entry.get("frame"):
        raise DomError(f"{label} is inside an iframe — chromectl acts on the main frame only; "
                       f"open the frame's URL in its own tab to act on it", "bad-args")
    bid = entry.get("backendNodeId")
    if bid:
        loc = by_backend(pg, bid, label)
        if loc.find():
            return loc, False
    role, name, nth = entry.get("role"), entry.get("nameFull") or entry.get("name"), entry.get("nth")
    if role and role != CLICKABLE and nth is not None:
        hits = role_matches(pg, role, name, exact=True)
        if nth < len(hits):
            bid2 = hits[nth][0]
            return by_backend(pg, bid2, label + " (re-found by role+name)"), True
    raise NotFound(f"{label} is gone — the page changed; run `snapshot` again")


# --------------------------------------------------------------------------
# tree helper
# --------------------------------------------------------------------------
EXPAND_ROLES = ("treeitem", "menuitem", "button", "link")


def _segment_match(pg, seg, scope):
    """Best AX node for one path segment: an exact (folded) name beats a substring,
    and with a scope only descendants of the previous item count."""
    for role in EXPAND_ROLES:
        hits = [h for h in role_matches(pg, role, seg) if _has_box(pg, h[0])]
        if scope is not None:
            hits = [h for h in hits if h[0] != scope and pg.call_on(scope, JS_CONTAINS, ("node", h[0]))]
        if hits:
            exact = [h for h in hits if _fold(h[1]) == _fold(seg)]
            return role, (exact or hits)[0]
    return None, None


def expand_path(pg, segments, timeout_ms):
    """Open a menu tree level by level: each segment is found under the previous one;
    a collapsed item is clicked open, an open one left alone, the last one clicked.
    Returns the steps taken. Raises NotFound naming the segment that never appeared."""
    steps, scope = [], None
    for k, seg in enumerate(segments):
        last = k == len(segments) - 1
        deadline = time.time() + timeout_ms / 1000
        while True:
            role, hit = _segment_match(pg, seg, scope)
            if hit or time.time() >= deadline:
                break
            time.sleep(POLL)
        if not hit:
            where = f" under {segments[k - 1]!r}" if k else ""
            raise NotFound(f"no tree/menu item named {seg!r}{where}")
        bid, name, props = hit
        expanded = props.get("expanded")
        loc = by_backend(pg, bid, f"{role} {name!r}")
        if last:
            click(pg, loc, timeout_ms)
            action = "clicked"
        elif expanded is True:
            action = "already-expanded"
        else:
            click(pg, loc, timeout_ms)
            action = "expanded" if expanded is False else "clicked"
        steps.append({"segment": seg, "role": role, "name": name, "action": action})
        scope = bid if role == "treeitem" else None
    return steps
