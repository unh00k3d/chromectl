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
  const wsN = s => (s || '').replace(/\s+/g, ' ').trim().normalize('NFC');
  const norm = s => wsN(s).toLowerCase().replace(/\u0307/g, '');
  const SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'HEAD', 'TITLE']);
  function textOf(el, memo) {
    // textContent minus <script>/<style>/<template> bodies, through open shadow roots
    if (memo.has(el)) return memo.get(el);
    let t = buttonValue(el);
    const kids = el.shadowRoot ? [...el.shadowRoot.childNodes, ...el.childNodes] : el.childNodes;
    for (const n of kids) {
      if (n.nodeType === 3) t += n.nodeValue;
      else if (n.nodeType === 1 && !SKIP.has(n.tagName)) t += ' ' + textOf(n, memo) + ' ';
    }
    memo.set(el, t);
    return t;
  }
  // <input type=submit value="Log in"> shows its value; it has no text
  const buttonValue = el => el.tagName === 'INPUT' && /^(submit|button|reset)$/.test(el.type) ? el.value : '';
  const labelOf = el => wsN(el.getAttribute('aria-label') || buttonValue(el) || el.innerText || el.textContent
                             || el.getAttribute('title') || el.getAttribute('alt') || '').slice(0, 70);
  const elInfo = el => el ? {tag: el.tagName.toLowerCase(), name: labelOf(el)} : null;
  function innermost(list) {
    const set = new Set(list);
    return list.filter(el => {
      for (const c of el.children) if (set.has(c)) return false;
      if (el.shadowRoot) for (const c of el.shadowRoot.children) if (set.has(c)) return false;
      return true;
    });
  }
  function textMatches(needle) {
    needle = norm(needle);
    const memo = new Map();
    return innermost(allElements(document).filter(el => !SKIP.has(el.tagName)
      && norm(textOf(el, memo)).includes(needle)));
  }
  function textFind(needle, exact) {
    const memo = new Map(), q = wsN(needle), qf = norm(needle);
    const ranks = [[], [], []];
    for (const el of allElements(document)) {
      if (SKIP.has(el.tagName)) continue;
      const raw = wsN(textOf(el, memo));
      if (exact) { if (raw === q) ranks[0].push(el); continue; }
      if (raw === q) ranks[0].push(el);
      else if (norm(raw) === qf) ranks[1].push(el);
      else if (norm(raw).includes(qf)) ranks[2].push(el);
    }
    let cands = [];
    for (const r of ranks) {
      const inn = innermost(r);
      if (inn.length) { cands = inn; break; }
    }
    const vis = cands.filter(visible);
    const chosen = vis[0] || cands[0] || null;
    __cx.lastMatch = {matched: cands.length, hit: elInfo(chosen)};
    return chosen;
  }
  function resolvePath(root, parts, idx) {
    const els = [...root.querySelectorAll(parts[idx])];
    if (idx === parts.length - 1) return els;
    let out = [];
    for (const el of els) if (el.shadowRoot) out.push(...resolvePath(el.shadowRoot, parts, idx + 1));
    return out;
  }
  function selectAll(root, sel) {
    if (!sel.includes('>>>')) return deepAll(root, sel);
    const parts = sel.split(/\s*>>>\s*/).map(s => s.trim());
    if (parts.some(p => !p)) throw new DOMException('invalid shadow selector', 'SyntaxError');
    return resolvePath(root, parts, 0);
  }
  function selectorFind(sel) {
    const els = selectAll(document, sel);
    const vis = els.filter(visible);
    const chosen = vis[0] || els[0] || null;
    __cx.lastMatch = {matched: els.length, hit: elInfo(chosen)};
    return chosen;
  }
  function hitAt(x, y) {
    let el = document.elementFromPoint(x, y);
    while (el && el.shadowRoot) {
      const inner = el.shadowRoot.elementFromPoint(x, y);
      if (!inner || inner === el) break;
      el = inner;
    }
    if (!el) return null;
    const info = elInfo(el);
    if (!info.name && el.id) info.name = '#' + el.id;
    return info;
  }
  function clickableFind(tag, text) {
    const memo = new Map();
    const els = allElements(document).filter(el => el.tagName.toLowerCase() === tag
      && wsN(textOf(el, memo)).slice(0, 1000) === text);
    const chosen = els[0] || null;
    __cx.lastMatch = {matched: els.length, hit: elInfo(chosen)};
    return chosen;
  }
  function flatParent(n) { return n.assignedSlot || n.parentNode || n.host; }
  function scrollable(el) {
    if (!el || el.nodeType !== 1) return false;
    const cs = getComputedStyle(el);
    const yes = s => s === 'auto' || s === 'scroll' || s === 'overlay';
    return ((yes(cs.overflowY) && el.scrollHeight > el.clientHeight + 1)
            || (yes(cs.overflowX) && el.scrollWidth > el.clientWidth + 1));
  }
  function scrollAt(x, y) {
    let el = document.elementFromPoint(x, y);
    while (el && el.shadowRoot) {
      const inner = el.shadowRoot.elementFromPoint(x, y);
      if (!inner || inner === el) break;
      el = inner;
    }
    for (let n = el; n; n = flatParent(n)) {
      if (n === document.body || n === document.documentElement) break;
      if (scrollable(n)) return n;
    }
    return document.scrollingElement || document.documentElement;
  }
  function treeScroller() {
    const roles = new Set(['tree', 'treegrid', 'listbox', 'menu', 'grid']);
    for (const el of allElements(document)) {
      const r = ((el.getAttribute && el.getAttribute('role')) || '').toLowerCase();
      if (!roles.has(r) || !visible(el)) continue;
      if (scrollable(el)) return el;
      for (let n = flatParent(el); n; n = flatParent(n)) {
        if (n === document.body || n === document.documentElement) break;
        if (scrollable(n)) return n;
      }
    }
    return document.scrollingElement || document.documentElement;
  }
  function textInView(text) {
    const els = textMatches(text);
    const vw = document.documentElement.clientWidth || window.innerWidth;
    const vh = document.documentElement.clientHeight || window.innerHeight;
    return els.some(el => {
      if (!visible(el)) return false;
      const r = el.getBoundingClientRect();
      if (r.bottom <= 0 || r.top >= vh || r.right <= 0 || r.left >= vw) return false;
      for (let n = flatParent(el); n && n.nodeType === 1; n = flatParent(n)) {
        if (n === document.body || n === document.documentElement) break;
        const cs = getComputedStyle(n);
        if (cs.overflow === 'visible' && cs.overflowX === 'visible' && cs.overflowY === 'visible')
          continue;
        const cr = n.getBoundingClientRect();
        if (r.bottom <= cr.top || r.top >= cr.bottom || r.right <= cr.left || r.left >= cr.right)
          return false;
      }
      return true;
    });
  }
  return {
    bySelector: selectorFind,
    byText: (t, exact) => textFind(t, exact),
    byClickable: clickableFind,
    anyVisibleSelector: sel => selectAll(document, sel).some(visible),
    anyVisibleText: t => textMatches(t).some(visible),
    visible, hitAt, elInfo,
    scrollAt, treeScroller, textInView,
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

JS_VISIBLE = r"""function() {
  if (!this.isConnected) return false;
  const r = this.getBoundingClientRect(), s = getComputedStyle(this);
  return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'
         && (this.checkVisibility ? this.checkVisibility() : true);
}"""

JS_CLICK_ID = r"""function() {
  if (!this.isConnected) return null;
  const SKIP = new Set(['SCRIPT','STYLE','NOSCRIPT','TEMPLATE','HEAD','TITLE']);
  const text = (el) => {
    let t = '';
    const kids = el.shadowRoot ? [...el.shadowRoot.childNodes, ...el.childNodes] : el.childNodes;
    for (const n of kids) {
      if (n.nodeType === 3) t += n.nodeValue;
      else if (n.nodeType === 1 && !SKIP.has(n.tagName)) t += ' ' + text(n) + ' ';
    }
    return t;
  };
  return {connected: true, tag: this.tagName ? this.tagName.toLowerCase() : '',
          text: text(this).replace(/\s+/g, ' ').trim().slice(0, 1000)};
}"""

# Is `el`, the innermost element under the mouse, the target `t` or a part of it (flat tree),
# or a <label> that activates it? Returns {ok} or {ok: false, cover: "div#modal.open"}.
JS_HIT_OF = r"""
  const cxHitOf = (el, t) => {
    const flatUp = n => n.assignedSlot || n.parentNode || n.host;
    for (let n = el; n; n = flatUp(n)) if (n === t) return {ok: true};
    for (let n = el; n; n = flatUp(n)) {
      if (n.tagName === 'LABEL' && n.control && n.control === t) return {ok: true};
    }
    if (!el || !el.tagName) return {ok: false, cover: 'nothing'};
    let d = el.tagName.toLowerCase();
    if (el.id) d += '#' + el.id;
    if (typeof el.className === 'string' && el.className.trim())
      d += '.' + el.className.trim().split(/\s+/).join('.');
    return {ok: false, cover: d};
  };
"""

JS_HIT = "function(x, y) {" + JS_HIT_OF + r"""
  // What a real click at (x, y) would land on: elementFromPoint, drilled through open
  // shadow roots. (DOM.getNodeForLocation misreports hits on scrolled pages.)
  let el = document.elementFromPoint(x, y);
  while (el && el.shadowRoot) {
    const inner = el.shadowRoot.elementFromPoint(x, y);
    if (!inner || inner === el) break;
    el = inner;
  }
  return cxHitOf(el, this);
}"""

# The page can move something over the target between the hit test and the press. So check the
# press itself, as it arrives: one that would go elsewhere is held back from the page, whole.
# It ends by itself, should we die in between.
JS_GUARD = "function() {" + JS_HIT_OF + r"""
  const types = ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click', 'dblclick',
                 'auxclick', 'contextmenu'];
  const g = {hit: null};
  const on = ev => {
    if (!ev.isTrusted) return;
    if (!g.hit) g.hit = cxHitOf(ev.composedPath()[0], this);
    if (!g.hit.ok) { ev.preventDefault(); ev.stopImmediatePropagation(); }
  };
  if (globalThis.__cxGuard) globalThis.__cxGuard.end();
  for (const t of types) window.addEventListener(t, on, true);
  g.end = () => { for (const t of types) window.removeEventListener(t, on, true); return g.hit; };
  setTimeout(g.end, 5000);
  globalThis.__cxGuard = g;
}"""
JS_GUARD_END = """(() => { const g = globalThis.__cxGuard; if (!g) return null;
  globalThis.__cxGuard = null; return g.end(); })()"""

JS_ROW_POINTS = r"""function() {
  const role = (this.getAttribute('role') || '').toLowerCase();
  if (role !== 'treeitem' && !role.startsWith('menuitem')) return null;
  const vw = document.documentElement.clientWidth || window.innerWidth;
  const vh = document.documentElement.clientHeight || window.innerHeight;
  const own = this.getBoundingClientRect();
  const clip = r => {
    const x0 = Math.max(r.left, 0), x1 = Math.min(r.right, vw);
    const y0 = Math.max(r.top, 0), y1 = Math.min(r.bottom, vh);
    return (x1 - x0 >= 1 && y1 - y0 >= 1) ? {left:x0, right:x1, top:y0, bottom:y1} : null;
  };
  const isItem = el => {
    const r = (el.getAttribute && el.getAttribute('role') || '').toLowerCase();
    return r === 'treeitem' || r.startsWith('menuitem');
  };
  const blocked = [];
  const collect = el => {
    if (el.shadowRoot) for (const c of el.shadowRoot.children) {
      if (isItem(c)) { const r = c.getBoundingClientRect(); if (r.width > 0 && r.height > 0) blocked.push(r); }
      collect(c);
    }
    for (const c of el.children) {
      if (isItem(c)) { const r = c.getBoundingClientRect(); if (r.width > 0 && r.height > 0) blocked.push(r); }
      collect(c);
    }
  };
  collect(this);
  const inBlocked = (x, y) => blocked.some(r => x >= r.left && x <= r.right && y >= r.top && y <= r.bottom);
  const pts = [];
  const push = (x, y) => {
    if (x < 0 || y < 0 || x >= vw || y >= vh) return;
    if (x < own.left || x > own.right || y < own.top || y > own.bottom) return;
    if (inBlocked(x, y)) return;
    if (pts.some(p => Math.abs(p[0] - x) < 2 && Math.abs(p[1] - y) < 2)) return;
    pts.push([x, y]);
  };
  const SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE']);
  const ARROW = /^[\s\u25b2-\u25c5\u2190-\u21ff\u2023\u00b7\u2022\u25b6\u25bc\u25b8\u25be\u25c0\u25c2\u25c4+\u2212-]+$/;
  const blockedNode = n => {
    for (let x = n.parentElement || (n.parentNode && n.parentNode.host);
         x && x !== this; x = x.parentElement || (x.parentNode && x.parentNode.host)) {
      if (isItem(x)) return true;
    }
    return false;
  };
  const isControlLike = el => {
    const tag = el.tagName;
    if (['BUTTON', 'INPUT', 'SELECT', 'TEXTAREA', 'OPTION'].includes(tag)) return true;
    const r = (el.getAttribute('role') || '').toLowerCase();
    if (r === 'button' || r === 'checkbox') return true;
    const al = (el.getAttribute('aria-label') || '').toLowerCase();
    if (/\b(toggle|expand|collapse|arrow|chevron)\b/.test(al)) return true;
    const cls = typeof el.className === 'string' ? el.className.toLowerCase() : '';
    return /\b(arrow|toggle|expander|chevron|caret|icon)\b/.test(cls);
  };
  const textNodes = [];
  const walkText = el => {
    const kids = el.shadowRoot ? [...el.shadowRoot.childNodes, ...el.childNodes] : el.childNodes;
    for (const n of kids) {
      if (n.nodeType === 3) {
        const t = (n.nodeValue || '').trim();
        if (t && !ARROW.test(t) && !blockedNode(n)) textNodes.push(n);
      } else if (n.nodeType === 1 && !SKIP.has(n.tagName) && !isControlLike(n)) walkText(n);
    }
  };
  const kids = this.shadowRoot ? [...this.shadowRoot.childNodes, ...this.childNodes] : this.childNodes;
  for (const n of kids) {
    if (n.nodeType === 3) {
      const t = (n.nodeValue || '').trim();
      if (t && !ARROW.test(t)) textNodes.push(n);
    } else if (n.nodeType === 1 && !SKIP.has(n.tagName) && !isControlLike(n)) walkText(n);
  }
  for (const n of textNodes) {
    const range = document.createRange();
    range.selectNodeContents(n);
    for (const r of range.getClientRects()) {
      if (r.width < 1 || r.height < 1) continue;
      const c = clip(r);
      if (c) push((c.left + c.right) / 2, (c.top + c.bottom) / 2);
    }
  }
  // Also allow free points of the row (no label text, or its point is obscured).
  const ownC = clip(own);
  if (ownC) {
    const step = Math.max(2, Math.min(8, (ownC.bottom - ownC.top) / 6));
    for (let y = ownC.top + step / 2; y < ownC.bottom && pts.length < 8; y += step) {
      const intervals = blocked.filter(r => y >= r.top && y <= r.bottom)
        .map(r => [Math.max(r.left, ownC.left), Math.min(r.right, ownC.right)])
        .filter(a => a[1] > a[0]).sort((a, b) => a[0] - b[0]);
      let x = ownC.left, found = false;
      for (const [a, b] of intervals) {
        if (a - x >= 4) { push((x + a) / 2, y); found = true; break; }
        if (b > x) x = b;
      }
      if (!found && ownC.right - x >= 4) push((x + ownC.right) / 2, y);
    }
  }
  return pts.slice(0, 8);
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
      (parseFloat(cs.opacity) === 0 || cs.color === 'rgba(0, 0, 0, 0)' || r.width <= 2 || r.height <= 2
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
    if (el.id) return tag + '#' + el.id;
    const t = (el.getAttribute('aria-label') || (cxEditable(el) ? '' : el.textContent) || '')
      .replace(/\s+/g, ' ').trim();
    return t ? `${tag} "${t.slice(0, 40)}"` : tag;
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
  const el = __cx.bySelector(sel);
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
        if domain == "Page" and getattr(self.c, "_page_enabled", False):
            return                      # the connection keeps Page enabled for its whole life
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
            if d == "Page":
                continue                # dialogs/nav events must survive this command
            try:
                self.c.call(f"{d}.disable", timeout=0.5)
            except Exception:
                pass
        self._enabled = []
        try:
            self.c.call("Runtime.releaseObjectGroup", {"objectGroup": WORLD}, timeout=0.5)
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

    def call_on(self, backend_id, fn_src, *args, return_by_value=True):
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
                                                       "arguments": argv, "returnByValue": return_by_value,
                                                       "awaitPromise": True})
            if "exceptionDetails" in r:
                raise JSError(_exc_text(r["exceptionDetails"]))
            return r["result"].get("value") if return_by_value else r["result"]
        return self._retry(go)

    def call_on_remote(self, backend_id, fn_src, *args):
        """Call fn_src with `this` = the node, returning the RemoteObject."""
        return self.call_on(backend_id, fn_src, *args, return_by_value=False)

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
            m = self.c.buf.pop(0)
            if not m.get("sessionId"):
                yield m
        while time.time() < until:
            try:
                m = self.c.q.get(timeout=max(0.02, min(0.2, until - time.time())))
            except queue.Empty:
                yield None
                continue
            if "__error__" in m:
                raise ConnectionError(m["__error__"])
            if m.get("sessionId"):
                continue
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
def _connected(pg, bid):
    try:
        return bool(pg.call_on(bid, "function(){return this.isConnected}"))
    except Exception:
        return False


class Locator:
    """A re-resolvable element query. ``find()`` returns a backendNodeId or None
    and records how many matched and which one was chosen in ``matches``/``hit``."""

    def __init__(self, pg, desc, find):
        self.pg, self.desc, self._find = pg, desc, find
        self.matches = 0
        self.hit = None
        self.refound = False
        self._pinned = None

    def pin(self, bid):
        """The element has been acted on: stay with it while it is attached. Its own text
        or name may follow the new value, and must not make it look like another one."""
        self._pinned = bid

    def find(self):
        if self._pinned is not None:
            if _connected(self.pg, self._pinned):
                return self._pinned
            res = self._find()            # replaced by a re-render; the counts stay
            return res[0] if isinstance(res, tuple) else res
        self.matches = 0
        self.hit = None
        res = self._find()
        if isinstance(res, tuple):
            bid, self.matches, self.hit = res
            return bid
        return res


def by_selector(pg, sel):
    import json as _j
    def find():
        remote = pg.eval(f"__cx.bySelector({_j.dumps(sel)})", by_value=False)
        info = pg.eval("__cx.lastMatch") or {}
        bid = pg.backend_of(remote)
        return bid, int(info.get("matched") or 0), info.get("hit")
    return Locator(pg, f"selector {sel!r}", find)


def by_text(pg, text, exact=False):
    import json as _j
    def find():
        remote = pg.eval(f"__cx.byText({_j.dumps(text)}, {'true' if exact else 'false'})",
                         by_value=False)
        info = pg.eval("__cx.lastMatch") or {}
        bid = pg.backend_of(remote)
        return bid, int(info.get("matched") or 0), info.get("hit")
    return Locator(pg, f"text {text!r}", find)


def _ws(s):
    return " ".join((s or "").split())


def _rank(text, query, exact=False):
    if exact:
        return 0 if _ws(text) == _ws(query) else None
    if _ws(text) == _ws(query):
        return 0
    if _fold(text) == _fold(query):
        return 1
    if _fold(query) in _fold(text):
        return 2
    return None


def _role_nodes(pg, role):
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
        props = {p["name"]: _ax_val(p.get("value")) for p in n.get("properties", [])}
        out.append((n["backendDOMNodeId"], nm, props))
    return out


def role_matches(pg, role, name=None, exact=False):
    """Non-ignored AX nodes with this role (and name), in document order: [(backend_id, name)]."""
    out = []
    for bid, nm, props in _role_nodes(pg, role):
        if name is not None:
            if exact:
                if _ws(nm) != _ws(name):
                    continue
            elif _fold(name) not in _fold(nm):
                continue
        out.append((bid, nm, props))
    return out


def _has_box(pg, bid):
    try:
        return bool(_quad(pg, bid, clip=False))
    except Exception:
        return False


def _is_visible(pg, bid):
    try:
        return bool(pg.call_on(bid, JS_VISIBLE))
    except Exception:
        return False


def by_role(pg, role, name=None, exact=False, nth=None):
    def find():
        ranked = []
        for bid, nm, props in _role_nodes(pg, role):
            r = 0 if name is None else _rank(nm, name, exact)
            if r is not None:
                ranked.append((r, bid, nm, props))
        if not ranked:
            return None, 0, None
        best = min(x[0] for x in ranked)
        hits = [x for x in ranked if x[0] == best]
        n = len(hits)
        if nth is not None:
            if nth >= n:
                return None, n, None
            bid, nm = hits[nth][1], hits[nth][2]
            return bid, n, {"role": role, "name": _ws(nm)}
        chosen = None
        for _, bid, nm, _ in hits:
            if _is_visible(pg, bid):
                chosen = (bid, nm)
                break
        if chosen is None:
            chosen = (hits[0][1], hits[0][2])
        return chosen[0], n, {"role": role, "name": _ws(chosen[1])}
    return Locator(pg, f"role={role} name={name!r}", find)


def by_backend(pg, bid, desc, hit=None):
    def find():
        try:
            st = pg.call_on(bid, "function(){return this.isConnected}")
        except Exception:
            return None, 0, None
        if not st:
            return None, 0, None
        return bid, 1, hit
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
                    pts = _row_points(pg, bid)
                    if not pts:
                        why = "not visible"
                        last = None
                    else:
                        pt0 = pts[0]
                        if last is None or abs(pt0[0] - last[0]) >= 1 or abs(pt0[1] - last[1]) >= 1:
                            last = pt0     # moved since the last poll: not stable yet
                            why = "not stable (moving)"
                        elif not hit_test:
                            return bid, pt0, st
                        else:
                            chosen, cover = None, None
                            for pt in pts:
                                hit = pg.call_on(bid, JS_HIT, pt[0], pt[1])
                                if hit.get("ok"):
                                    chosen = pt
                                    break
                                cover = hit.get("cover") or "nothing"
                            if chosen is not None:
                                return bid, chosen, st
                            # it stood still; keep `last` so the next poll re-tests the hit
                            # instead of reporting a phantom "moving"
                            why = f"obscured by <{cover or 'nothing'}>"
        except JSError:
            raise
        except DomError:
            raise
        except Exception as e:          # node vanished mid-check, context swapped, ...
            # cut short by the deadline: the last real reason says more than the cut-off call
            if time.time() < deadline or why == "not found":
                why = f"unstable ({str(e)[:60]})"
            last = None
        if time.time() >= deadline:
            raise DomError(why)
        time.sleep(0.05 if why.startswith("not stable") else POLL)


def _row_points(pg, bid):
    """Candidate click points, best first: a treeitem/menuitem's own row label (not a
    descendant item, checkbox or arrow), else the element's visible centre."""
    try:
        pts = pg.call_on(bid, JS_ROW_POINTS)
    except Exception:
        pts = None
    if pts:
        out = [(float(p[0]), float(p[1])) for p in pts if isinstance(p, list) and len(p) == 2]
        if out:
            return out
    pt = _quad(pg, bid)
    return [pt] if pt else []


def _mouse(pg, typ, x, y, **kw):
    pg.c.call("Input.dispatchMouseEvent", {"type": typ, "x": x, "y": y, **kw})


MOUSE_BUTTON_BITS = {"left": 1, "right": 2, "middle": 4}
MODIFIER_NAMES = {"Shift": "Shift", "Ctrl": "Control", "Control": "Control", "Alt": "Alt",
                  "Meta": "Meta", "Cmd": "Meta", "Command": "Meta"}


def modifier_mask(spec):
    """Parse `Shift,Mod` (or `Shift+Mod`) into the CDP modifiers bit field."""
    if not spec:
        return 0
    bits = 0
    for raw in str(spec).replace("+", ",").split(","):
        name = raw.strip()
        if not name:
            continue
        if name == "Mod":
            name = "Meta" if sys.platform == "darwin" else "Control"
        elif name in MODIFIER_NAMES:
            name = MODIFIER_NAMES[name]
        else:
            raise DomError(f"unknown modifier {name!r} (valid: Shift, Ctrl, Alt, Meta, Mod)",
                           "bad-args")
        bits |= MOD_BITS[name]
    return bits


def _press_release(pg, x, y, *, button="left", count=1, modifiers=0):
    bits = MOUSE_BUTTON_BITS[button]
    kw = {"button": button, "modifiers": modifiers}
    _mouse(pg, "mousePressed", x, y, buttons=bits, clickCount=count, **kw)
    _mouse(pg, "mouseReleased", x, y, buttons=0, clickCount=count, **kw)


def _press_on(pg, loc, timeout_ms, press, modifiers=0):
    """Aim at the element and call press(x, y), again if something got in its way."""
    deadline = time.time() + timeout_ms / 1000
    while True:
        bid, (x, y), _ = _actionable(pg, loc, deadline)
        _mouse(pg, "mouseMoved", x, y, modifiers=modifiers)
        try:
            pg.call_on(bid, JS_GUARD)
        except Exception:               # replaced as the mouse arrived: aim again
            if time.time() >= deadline:
                raise DomError("detached") from None
            continue
        press(x, y)
        try:
            hit = pg.eval(JS_GUARD_END)
        except Exception:
            hit = None                  # the press took the page away
        if not hit or hit["ok"]:
            return
        if time.time() >= deadline:
            raise DomError(f"obscured by <{hit['cover']}>")
        time.sleep(POLL)


def click(pg, loc, timeout_ms, modifiers=0):
    _press_on(pg, loc, timeout_ms, lambda x, y: _press_release(pg, x, y, modifiers=modifiers), modifiers)


def double_click(pg, loc, timeout_ms, modifiers=0):
    def press(x, y):
        _press_release(pg, x, y, count=1, modifiers=modifiers)
        _press_release(pg, x, y, count=2, modifiers=modifiers)
    _press_on(pg, loc, timeout_ms, press, modifiers)


def right_click(pg, loc, timeout_ms, modifiers=0):
    _press_on(pg, loc, timeout_ms,
              lambda x, y: _press_release(pg, x, y, button="right", modifiers=modifiers), modifiers)


def hover(pg, loc, timeout_ms):
    _, (x, y), _ = _actionable(pg, loc, time.time() + timeout_ms / 1000, enabled=False)
    _mouse(pg, "mouseMoved", x, y)


def _check_point(pg, x, y):
    vw, vh = _viewport(pg)
    if not vw or not vh:
        raise DomError("could not read the viewport size", "bad-args")
    if not (0 <= x < vw and 0 <= y < vh):
        raise DomError(f"point {x:g},{y:g} is outside the viewport ({vw:g}x{vh:g} CSS px)",
                       "bad-args")


def hit_at(pg, x, y):
    return pg.eval(f"__cx.hitAt({x!r}, {y!r})")


def click_at(pg, x, y, modifiers=0):
    _check_point(pg, x, y)
    _mouse(pg, "mouseMoved", x, y, modifiers=modifiers)
    _press_release(pg, x, y, modifiers=modifiers)


def double_click_at(pg, x, y, modifiers=0):
    _check_point(pg, x, y)
    _mouse(pg, "mouseMoved", x, y, modifiers=modifiers)
    _press_release(pg, x, y, count=1, modifiers=modifiers)
    _press_release(pg, x, y, count=2, modifiers=modifiers)


def right_click_at(pg, x, y, modifiers=0):
    _check_point(pg, x, y)
    _mouse(pg, "mouseMoved", x, y, modifiers=modifiers)
    _press_release(pg, x, y, button="right", modifiers=modifiers)


def hover_at(pg, x, y):
    _check_point(pg, x, y)
    _mouse(pg, "mouseMoved", x, y)


# --------------------------------------------------------------------------
# scrolling
# --------------------------------------------------------------------------
JS_SCROLL_INFO = r"""function() {
  const se = document.scrollingElement || document.documentElement;
  const root = this === se || this === document.documentElement || this === document.body;
  const t = root ? se : this;
  const cw = root ? (document.documentElement.clientWidth || window.innerWidth) : t.clientWidth;
  const ch = root ? (document.documentElement.clientHeight || window.innerHeight) : t.clientHeight;
  const x = root ? (window.scrollX || se.scrollLeft || 0) : t.scrollLeft;
  const y = root ? (window.scrollY || se.scrollTop || 0) : t.scrollTop;
  return {x, y, maxX: Math.max(0, t.scrollWidth - cw), maxY: Math.max(0, t.scrollHeight - ch),
          cw, ch};
}"""

JS_DESC = r"""function() {
  const se = document.scrollingElement || document.documentElement;
  if (this === se || this === document.documentElement || this === document.body) return 'page';
  let d = this.tagName.toLowerCase();
  if (this.id) d += '#' + this.id;
  else if (typeof this.className === 'string' && this.className.trim())
    d += '.' + this.className.trim().split(/\s+/).join('.');
  return '<' + d + '>';
}"""

JS_SCROLL_TO = r"""function(x, y) {
  const se = document.scrollingElement || document.documentElement;
  const root = this === se || this === document.documentElement || this === document.body;
  const opts = {};
  if (x !== null && x !== undefined) opts.left = x;
  if (y !== null && y !== undefined) opts.top = y;
  if (root) window.scrollTo(opts); else this.scrollTo(opts);
}"""

JS_SCROLL_PARENT = r"""function() {
  const flatParent = n => n.assignedSlot || n.parentNode || n.host;
  const scrollable = el => {
    if (!el || el.nodeType !== 1) return false;
    const cs = getComputedStyle(el);
    const yes = s => s === 'auto' || s === 'scroll' || s === 'overlay';
    return ((yes(cs.overflowY) && el.scrollHeight > el.clientHeight + 1)
            || (yes(cs.overflowX) && el.scrollWidth > el.clientWidth + 1));
  };
  for (let n = flatParent(this); n; n = flatParent(n)) {
    if (n === document.body || n === document.documentElement) break;
    if (scrollable(n)) return n;
  }
  return document.scrollingElement || document.documentElement;
}"""


def _root_scroller_bid(pg):
    pg.enable("DOM")
    remote = pg.eval("document.scrollingElement || document.documentElement", by_value=False)
    bid = pg.backend_of(remote)
    if bid is None:
        raise DomError("could not find the page scroller", "bad-args")
    return bid


def _prepare_scroll(pg, loc, deadline):
    if loc is not None:
        _, pt, _ = _actionable(pg, loc, deadline, enabled=False, hit_test=False)
        pg.enable("DOM")
        remote = pg.eval(f"__cx.scrollAt({pt[0]!r}, {pt[1]!r})", by_value=False)
        bid = pg.backend_of(remote) or _root_scroller_bid(pg)
        point = pt
    else:
        bid = _root_scroller_bid(pg)
        vw, vh = _viewport(pg)
        if not vw or not vh:
            raise DomError("could not read the viewport size", "bad-args")
        point = (vw / 2, vh / 2)
    desc = pg.call_on(bid, JS_DESC) or "page"
    info = pg.call_on(bid, JS_SCROLL_INFO) or {}
    return point, bid, info, desc


def _wheel(pg, x, y, dx=0, dy=0, modifiers=0):
    _mouse(pg, "mouseWheel", x, y, deltaX=dx, deltaY=dy, modifiers=modifiers)


def _settle(pg, bid, quiet=0.05, timeout=2.0, target=None):
    end = time.time() + max(0.05, timeout)
    last, since = None, time.time()
    info = {}
    while True:
        try:
            info = pg.call_on(bid, JS_SCROLL_INFO) or {}
        except Exception:
            return info
        if target is not None:
            tx, ty = target
            if abs(info.get("x", 0) - tx) <= 0.75 and abs(info.get("y", 0) - ty) <= 0.75:
                return info
        cur = (info.get("x"), info.get("y"))
        if cur != last:
            last, since = cur, time.time()
        elif time.time() - since >= quiet:
            return info
        if time.time() >= end:
            return info
        time.sleep(0.015)


def _at_end(info):
    return (info.get("maxX", 0) <= info.get("x", 0) + 1
            and info.get("maxY", 0) <= info.get("y", 0) + 1)


def _scroll_result(desc, before, after, extra=None):
    out = {
        "element": desc,
        "scrolled": {"x": round(after.get("x", 0) - before.get("x", 0), 3),
                     "y": round(after.get("y", 0) - before.get("y", 0), 3)},
        "position": {"x": round(after.get("x", 0), 3), "y": round(after.get("y", 0), 3)},
        "atEnd": _at_end(after),
    }
    if extra:
        out.update(extra)
    return out


def scroll_default(pg, loc, timeout_ms):
    deadline = time.time() + timeout_ms / 1000
    point, bid, before, desc = _prepare_scroll(pg, loc, deadline)
    if before.get("maxY", 0) > before.get("y", 0) + 0.5:
        dx, dy = 0, before.get("ch") or 0
    elif before.get("maxX", 0) > before.get("x", 0) + 0.5:
        dx, dy = before.get("cw") or 0, 0
    else:
        dx, dy = 0, before.get("ch") or 0
    _wheel(pg, point[0], point[1], dx=dx, dy=dy)
    after = _settle(pg, bid, quiet=0.04, timeout=max(0.2, min(1.5, deadline - time.time())))
    return _scroll_result(desc, before, after)


def scroll_by(pg, loc, dx, dy, timeout_ms):
    deadline = time.time() + timeout_ms / 1000
    point, bid, before, desc = _prepare_scroll(pg, loc, deadline)
    _wheel(pg, point[0], point[1], dx=dx, dy=dy)
    after = _settle(pg, bid, quiet=0.04, timeout=max(0.2, min(1.5, deadline - time.time())))
    return _scroll_result(desc, before, after)


def scroll_to(pg, loc, where, timeout_ms):
    deadline = time.time() + timeout_ms / 1000
    point, bid, before, desc = _prepare_scroll(pg, loc, deadline)
    x = y = None
    if where == "bottom":
        if before.get("maxY", 0) > 0:
            y = before["maxY"]
        elif before.get("maxX", 0) > 0:
            x = before["maxX"]
    elif where == "top":
        if before.get("maxY", 0) > 0:
            y = 0
        elif before.get("maxX", 0) > 0:
            x = 0
    if x is not None or y is not None:
        pg.call_on(bid, JS_SCROLL_TO, x, y)
    target = (before.get("x", 0) if x is None else x,
              before.get("y", 0) if y is None else y)
    after = _settle(pg, bid, quiet=0.15, timeout=max(0.3, min(4.0, deadline - time.time())),
                    target=target)
    return _scroll_result(desc, before, after)


def scroll_into(pg, loc, timeout_ms):
    deadline = time.time() + timeout_ms / 1000
    pg.enable("DOM")
    while True:
        bid, why = None, "not found"
        try:
            bid = loc.find()
            if bid is not None:
                st = pg.call_on(bid, JS_STATE)
                if st and st.get("connected") and st.get("visible"):
                    break
                why = "not visible" if st and st.get("connected") else "not found"
        except DomError:
            raise
        except Exception:
            why = "unstable"
        bid = None
        if time.time() >= deadline:
            raise DomError(why)
        time.sleep(POLL)
    remote = pg.call_on_remote(bid, JS_SCROLL_PARENT)
    scroller = pg.backend_of(remote) or _root_scroller_bid(pg)
    desc = pg.call_on(scroller, JS_DESC) or "page"
    before = pg.call_on(scroller, JS_SCROLL_INFO) or {}
    try:
        pg.c.call("DOM.scrollIntoViewIfNeeded", {"backendNodeId": bid})
    except Exception:
        pass
    after = _settle(pg, scroller, quiet=0.2,
                    timeout=max(0.3, min(4.0, deadline - time.time())))
    if desc != "page":
        root = _root_scroller_bid(pg)
        if root != scroller:
            _settle(pg, root, quiet=0.2,
                    timeout=max(0.2, min(2.0, deadline - time.time())))
            after = pg.call_on(scroller, JS_SCROLL_INFO) or after
    return _scroll_result(desc, before, after,
                          {"into": loc.desc, "matched": loc.matches, "hit": loc.hit})


def scroll_until_text(pg, loc, text, timeout_ms):
    import json as _j
    deadline = time.time() + timeout_ms / 1000
    point, bid, before, desc = _prepare_scroll(pg, loc, deadline)
    expr = f"__cx.textInView({_j.dumps(text)})"
    while True:
        try:
            if pg.eval(expr):
                after = pg.call_on(bid, JS_SCROLL_INFO) or before
                return _scroll_result(desc, before, after,
                                      {"found": True, "untilText": text})
        except DomError:
            raise
        except Exception:
            pass
        if time.time() >= deadline:
            raise DomError(f"timeout: text {text!r} was not found after scrolling", "timeout")
        info = pg.call_on(bid, JS_SCROLL_INFO) or before
        maxy, maxx = info.get("maxY", 0), info.get("maxX", 0)
        py, px = info.get("y", 0), info.get("x", 0)
        if maxy > py + 0.5:
            dx, dy = 0, max(20, min((info.get("ch") or 300) * 0.9, maxy - py))
        elif maxx > px + 0.5:
            dx, dy = max(20, min((info.get("cw") or 300) * 0.9, maxx - px)), 0
        else:
            # At the end: give an infinite feed a moment to load another batch.
            end_wait = min(deadline, time.time() + 0.3)
            moved = False
            while time.time() < end_wait:
                time.sleep(0.03)
                try:
                    if pg.eval(expr):
                        after = pg.call_on(bid, JS_SCROLL_INFO) or info
                        return _scroll_result(desc, before, after,
                                              {"found": True, "untilText": text})
                except DomError:
                    raise
                except Exception:
                    pass
                info2 = pg.call_on(bid, JS_SCROLL_INFO) or info
                if (info2.get("maxY"), info2.get("maxX")) != (maxy, maxx):
                    info = info2
                    moved = True
                    break
            if not moved:
                raise DomError(f"text {text!r} was not found (reached the end)", "not-found")
            continue
        _wheel(pg, point[0], point[1], dx=dx, dy=dy)
        _settle(pg, bid, quiet=0.03, timeout=min(0.5, max(0.1, deadline - time.time())))


# --------------------------------------------------------------------------
# dragging
# --------------------------------------------------------------------------
def _point_valid(pg, bid, pt):
    try:
        vw, vh = _viewport(pg)
        x, y = pt
        if not vw or not vh or not (0 <= x < vw and 0 <= y < vh):
            return False
        hit = pg.call_on(bid, JS_HIT, x, y)
        return bool(hit and hit.get("ok"))
    except Exception:
        return False


def _resolve_drag(pg, src_loc, src_at, dst_loc, dst_at, dst_by, deadline):
    src_hit = None
    if src_at is not None:
        _check_point(pg, src_at[0], src_at[1])
        src_bid, src_pt = None, src_at
        src_hit = hit_at(pg, src_at[0], src_at[1])
    else:
        src_bid, src_pt, _ = _actionable(pg, src_loc, deadline, enabled=False)
    if dst_by is not None:
        tx, ty = src_pt[0] + dst_by[0], src_pt[1] + dst_by[1]
        try:
            _check_point(pg, tx, ty)
        except DomError:
            raise DomError(
                f"drag destination {tx:g},{ty:g} is outside the viewport; "
                f"use a smaller --by or scroll first", "bad-args") from None
        return src_pt, (tx, ty)
    if dst_at is not None:
        _check_point(pg, dst_at[0], dst_at[1])
        if src_bid is not None and not _point_valid(pg, src_bid, src_pt):
            src_bid, src_pt, _ = _actionable(pg, src_loc, deadline, enabled=False)
        elif src_bid is None and hit_at(pg, src_pt[0], src_pt[1]) != src_hit:
            raise DomError("the source point no longer hits the same element; "
                           "use a locator source or scroll so both fit", "bad-args")
        return src_pt, dst_at
    dst_bid, dst_pt, _ = _actionable(pg, dst_loc, deadline, enabled=False)
    if src_bid is not None:
        if not _point_valid(pg, src_bid, src_pt):
            try:
                src_bid, src_pt, _ = _actionable(pg, src_loc, deadline, enabled=False)
            except DomError:
                raise DomError(
                    f"source {src_loc.desc} and target {dst_loc.desc} are not both visible "
                    f"in the viewport; scroll so both fit, or use --to/--by", "bad-args") from None
            if not _point_valid(pg, dst_bid, dst_pt):
                raise DomError(
                    f"source {src_loc.desc} and target {dst_loc.desc} are not both visible "
                    f"in the viewport; scroll so both fit, or use --to/--by", "bad-args")
    elif hit_at(pg, src_pt[0], src_pt[1]) != src_hit:
        raise DomError(
            f"scrolling {dst_loc.desc} into view moved the page under the source point; "
            f"use a locator source or scroll so both fit", "bad-args")
    return src_pt, dst_pt


def _drain_drag_intercepted(pg, wait_s):
    data = None
    end = time.time() + wait_s
    for m in pg.events(end):
        if m and m.get("method") == "Input.dragIntercepted":
            data = (m.get("params") or {}).get("data")
            break
    return data


def _drag_dispatch(pg, src_pt, dst_pt, steps, modifiers=0):
    sx, sy = src_pt
    tx, ty = dst_pt
    steps = max(1, int(steps))
    pts = [(sx + (tx - sx) * i / steps, sy + (ty - sy) * i / steps)
           for i in range(1, steps + 1)]
    down, last, native = False, (sx, sy), False
    try:
        pg.c.call("Input.setInterceptDrags", {"enabled": True})
        _mouse(pg, "mouseMoved", sx, sy, modifiers=modifiers)
        _mouse(pg, "mousePressed", sx, sy, button="left", buttons=1, clickCount=1,
               modifiers=modifiers)
        down = True
        data = None
        idx = 0
        probe = min(len(pts), max(2, min(4, len(pts))))
        for i in range(probe):
            x, y = pts[i]
            last = (x, y)
            _mouse(pg, "mouseMoved", x, y, button="left", buttons=1, modifiers=modifiers)
            idx = i + 1
            data = _drain_drag_intercepted(pg, 0.03)
            if data:
                break
        if not data:
            while idx < len(pts):
                x, y = pts[idx]
                last = (x, y)
                _mouse(pg, "mouseMoved", x, y, button="left", buttons=1, modifiers=modifiers)
                idx += 1
                data = _drain_drag_intercepted(pg, 0.0)
                if data:
                    break
                time.sleep(0.004)
        if not data:
            data = _drain_drag_intercepted(pg, 0.04)
        if data:
            native = True
            for typ in ("dragEnter", "dragOver", "drop"):
                pg.c.call("Input.dispatchDragEvent",
                          {"type": typ, "x": tx, "y": ty, "data": data, "modifiers": modifiers})
            last = (tx, ty)
        else:
            _mouse(pg, "mouseReleased", tx, ty, button="left", buttons=0, clickCount=1,
                   modifiers=modifiers)
            down = False
            last = (tx, ty)
        return native
    finally:
        if down:
            try:
                _mouse(pg, "mouseReleased", last[0], last[1], button="left", buttons=0,
                       clickCount=1, modifiers=modifiers)
            except Exception:
                pass
        try:
            pg.c.call("Input.setInterceptDrags", {"enabled": False})
        except Exception:
            pass


def drag(pg, src_loc, src_at, dst_loc, dst_at, dst_by, timeout_ms, steps=10, modifiers=0):
    deadline = time.time() + timeout_ms / 1000
    src_pt, dst_pt = _resolve_drag(pg, src_loc, src_at, dst_loc, dst_at, dst_by, deadline)
    native = _drag_dispatch(pg, src_pt, dst_pt, steps, modifiers=modifiers)
    return {"from": {"x": src_pt[0], "y": src_pt[1]},
            "to": {"x": dst_pt[0], "y": dst_pt[1]}, "native": native}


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


def _focus_note(pg, loc):
    """Where the focus went, for the message of a mismatch. Not an error by itself: a
    one-time-code field moves on by design once it has its digit."""
    try:
        bid = loc.find()
    except NotFound:
        bid = None
    fs = _focus_state(pg, bid) if bid is not None else None
    return f" ({fs.get('active') or 'another element'} has the focus now)" if fs and not fs.get("took") else ""


def _read_back(pg, loc, expected):
    """Read the field back after input events settle (a framework may re-render it),
    re-finding it through the locator when the page replaced the node. Raises mismatch
    with expected/actual; returns {verified: false} when nothing can be read."""
    deadline = time.time() + VERIFY_POLL
    last = None
    while True:
        try:
            bid = loc.find()
        except NotFound:
            bid = None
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
    raise DomError(msg + _focus_note(pg, loc), "mismatch", expected=exp_cmp, actual=act_cmp)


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
    loc.pin(bid)
    if tag == "select":
        chosen = pg.call_on(bid, JS_SELECT_OPTION, value)
        if chosen is None:
            raise DomError(f"no option {value!r} in {loc.desc}", "not-found")
        return _read_back(pg, loc, chosen)
    if tag == "input" and typ in SPECIAL_INPUT_TYPES:
        pg.call_on(bid, JS_SET_NATIVE, value)
        return _read_back(pg, loc, value)
    pg.call_on(bid, JS_SELECT_ALL)
    if tag == "textarea" and (pg.call_on(bid, JS_READ_VALUE) or {}).get("hidden_editor"):
        # Monaco keeps the document outside its hidden textarea: a DOM selection only covers
        # the part in it. Not for other fields, where the page may use the shortcut itself.
        key(pg, "Mod+A")
    if value:
        pg.c.call("Input.insertText", {"text": value})
    else:
        key(pg, "Delete")
    try:
        pg.call_on(bid, JS_CHANGE)
    except Exception:
        pass
    return _read_back(pg, loc, value)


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
SHIFTED = {"1": "!", "2": "@", "3": "#", "4": "$", "5": "%", "6": "^", "7": "&", "8": "*",
           "9": "(", "0": ")", "-": "_", "=": "+", "[": "{", "]": "}", "\\": "|", ";": ":",
           "'": '"', ",": "<", ".": ">", "/": "?", "`": "~"}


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
                key_name = natural = SHIFTED[ch]
        elif ch in PUNCT_KEYS:
            code, vk, need_shift = PUNCT_KEYS[ch]
            if need_shift and not mods:
                derived_shift = True
            if "Shift" in modset:
                key_name = SHIFTED.get(ch, ch)
            natural = key_name
        else:
            code, vk, natural = "", 0, ch
    else:
        raise DomError(f"unknown key {spec!r} (valid: {VALID_KEYS})", "bad-args")
    bits = sum(MOD_BITS[m] for m in modset) | (MOD_BITS["Shift"] if derived_shift else 0)
    text = "" if (modset & _EVENT_MODS) else natural
    if name == "Tab" and "Shift" in modset:
        text = ""                       # moves the focus back; Shift+Enter still breaks a line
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
    """Compatibility shim: in-flight state lives on the connection, fed by its reader."""

    IGNORE = {"WebSocket", "EventSource"}

    def __init__(self, pg):
        self.pg = pg
        pg.c.start_network(wait=True)
        self.c = pg.c

    @property
    def inflight(self):
        return self.c.tracker.inflight

    def feed(self, m):
        self.c.tracker.feed(m)

    def idle(self, idle_ms):
        return self.c.tracker.idle(idle_ms)


def wait_network_idle(pg, timeout_ms, idle_ms=500, tracker=None, on_event=None, on_tick=None):
    """Wait until the connection tracker has had nothing in flight for `idle_ms`."""
    c = pg.c
    c.start_network()
    if tracker is None:
        tr = c.tracker
    elif isinstance(tracker, NetworkTracker):
        tr = tracker.c.tracker
    else:
        tr = tracker
    deadline = time.time() + timeout_ms / 1000
    next_tick = 0.0
    while True:
        now = time.time()
        if on_tick is not None and now >= next_tick:
            try:
                on_tick()
            except Exception:
                pass
            next_tick = now + 0.25
        if tr.idle(idle_ms):
            return
        if now >= deadline:
            break
        m = c.next(min(0.05, max(0.0, deadline - now)))
        if isinstance(m, dict) and "__error__" in m:
            raise ConnectionError(m["__error__"])
        if m is not None and on_event:
            on_event(m)
    if not tr.idle(idle_ms):
        urls = tr.busy_with(5)
        detail = f"{tr.count} request(s) in flight" if tr.count else "the page keeps sending requests"
        if urls:
            detail += ": " + ", ".join(urls)
        raise DomError(f"timeout waiting for network idle ({detail})", "timeout", inflight=urls)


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
TEXT_LIMIT = 1000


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


def _css_escape(ident):
    out = []
    for i, ch in enumerate(ident):
        code = ord(ch)
        if code == 0:
            out.append("\ufffd")
        elif (code <= 0x1f or code == 0x7f or (i == 0 and ch.isdigit())
              or (i == 1 and ch.isdigit() and ident[0] == "-")):
            out.append(f"\\{code:x} ")
        elif i == 0 and ch == "-" and len(ident) == 1:
            out.append("\\-")
        elif code >= 0x80 or ch in "-_" or ch.isalnum():
            out.append(ch)
        else:
            out.append("\\" + ch)
    return "".join(out)


def _css_path(doc, i):
    parts = []
    while i is not None and i >= 0:
        nm = doc["name"][i].lower()
        if doc["type"][i] != 1 or nm in ("html", "body"):
            break
        a = doc["attrs"][i]
        if a.get("id"):
            parts.insert(0, "#" + _css_escape(a["id"]))
            return " > ".join(parts)
        p = doc["parent"][i]
        sibs = [j for j in doc["children"].get(p, []) if doc["name"][j] == doc["name"][i]]
        parts.insert(0, nm + (f":nth-of-type({sibs.index(i) + 1})" if len(sibs) > 1 else ""))
        i = p
    return ("body > " + " > ".join(parts)) if parts else "body"


def _selector_map(pg):
    """backendNodeId → a unique CSS selector, crossing open shadow roots with ` >>> `.
    Built from DOM.getDocument(pierce=True), whose shadow roots keep their real parent;
    duplicate ids are never used as anchors."""
    try:
        pg.enable("DOM")
        root = pg.c.call("DOM.getDocument", {"depth": -1, "pierce": True}, timeout=60)["root"]
    except Exception:
        return {}
    out = {}

    def attrs_of(node):
        a = node.get("attributes") or []
        return {a[i]: a[i + 1] for i in range(0, len(a) - 1, 2)}

    def elem_children(node):
        return [c for c in node.get("children", []) if c.get("nodeType") == 1]

    def id_counts(container):
        counts = {}

        def gather(n):
            for c in n.get("children", []):
                if c.get("nodeType") != 1:
                    continue
                v = attrs_of(c).get("id")
                if v:
                    counts[v] = counts.get(v, 0) + 1
                gather(c)
        gather(container)
        return counts

    def walk_root(container, prefix, is_doc=False):
        ids = id_counts(container)

        def walk_all(sibs, parent_chain):
            total, seen = {}, {}
            for n in sibs:
                tag = (n.get("nodeName") or "").lower()
                total[tag] = total.get(tag, 0) + 1
            for n in sibs:
                tag = (n.get("nodeName") or "").lower()
                seen[tag] = seen.get(tag, 0) + 1
                walk_elem(n, tag, f":nth-of-type({seen[tag]})" if total[tag] > 1 else "", parent_chain)

        def walk_elem(node, tag, nth, parent_chain):
            a = attrs_of(node)
            idv = a.get("id")
            if idv and ids.get(idv) == 1:
                chain = ["#" + _css_escape(idv)]
            else:
                chain = parent_chain + [tag + nth]
            local = " > ".join(chain)
            full = f"{prefix} >>> {local}" if prefix else local
            if node.get("backendNodeId"):
                out[node["backendNodeId"]] = full
            walk_all(elem_children(node), chain)
            for sr in node.get("shadowRoots", []):
                walk_root(sr, full)

        if is_doc:
            html = next((c for c in container.get("children", [])
                         if c.get("nodeType") == 1 and (c.get("nodeName") or "").lower() == "html"), None)
            body = None
            if html:
                body = next((c for c in html.get("children", [])
                             if c.get("nodeType") == 1 and (c.get("nodeName") or "").lower() == "body"), None)
            if body is not None:
                walk_elem(body, "body", "", [])
                return
        walk_all(elem_children(container), [])

    walk_root(root, "", True)
    return out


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
    sel_map = _selector_map(pg)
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
            tag = click_text = None
            if src == "ax":
                role, name, nth = info["role"], info["name"], info["nth"]
                props, value = info["props"], info["value"]
            else:
                role, props, value, nth = CLICKABLE, {}, None, None
                tag = doc["name"][i].lower()
                click_text = _node_text(doc, i, limit=TEXT_LIMIT)
                name = (info or {}).get("name") or click_text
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
                     "backendNodeId": bid,
                     "selector": sel_map.get(bid) or _css_path(doc, i),
                     "inViewport": in_vp, "nth": nth, "_main": in_main}
            if tag is not None:
                entry["tag"] = tag
            if click_text is not None:
                entry["text"] = click_text
            if name and len(name) > 70:
                entry["nameFull"] = name          # the ref fallback matches the whole name
            if not main_doc:
                entry["frame"] = True             # inside an iframe: not actionable by ref
            picked.append(((doc["i"], i), entry))
    picked.sort(key=lambda x: x[0])
    counts = {}
    for _, e in picked:
        key = ((CLICKABLE, e.get("tag"), e.get("text")) if e["role"] == CLICKABLE
               else (e["role"], e.get("nameFull") or e["name"]))
        counts[key] = counts.get(key, 0) + 1
    for _, e in picked:
        key = ((CLICKABLE, e.get("tag"), e.get("text")) if e["role"] == CLICKABLE
               else (e["role"], e.get("nameFull") or e["name"]))
        e["unique"] = counts[key] == 1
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


def _ref_expected_name(entry):
    return _ws(entry.get("nameFull") or entry.get("name") or "")


def _current_ref_identity(pg, bid, role):
    """The node's live role/name (or tag/text for generic-clickable) as a dict, or None
    when the node is gone."""
    try:
        if role == CLICKABLE:
            cur = pg.call_on(bid, JS_CLICK_ID)
            if not cur or not cur.get("connected"):
                return None
            return {"tag": cur.get("tag", ""), "text": _ws(cur.get("text", ""))}
        connected = pg.call_on(bid, "function(){return this.isConnected === true}")
        if not connected:
            return None
    except Exception:
        return None
    try:
        pg.enable("Accessibility")
        nodes = pg.c.call("Accessibility.getPartialAXTree",
                          {"backendNodeId": bid, "fetchRelatives": False}).get("nodes", [])
    except Exception:
        return None
    if not nodes:
        return None
    n = nodes[0]
    if n.get("ignored"):
        return {"ignored": True, "role": "", "name": ""}
    return {"role": _ax_val(n.get("role")) or "",
            "name": _ws(_ax_val(n.get("name")) or "")}


def _same_identity(entry, cur):
    if not cur or cur.get("ignored"):
        return False
    if entry.get("role") == CLICKABLE:
        tag = entry.get("tag") or ""
        text = _ws(entry.get("text") if entry.get("text") is not None
                   else entry.get("nameFull") or entry.get("name") or "")
        return cur.get("tag") == tag and cur.get("text") == text
    return (cur.get("role") == entry.get("role")
            and cur.get("name") == _ref_expected_name(entry))


def _clickable_matches(pg, tag, text):
    import json as _j
    remote = pg.eval(f"__cx.byClickable({_j.dumps(tag)}, {_j.dumps(text)})", by_value=False)
    info = pg.eval("__cx.lastMatch") or {}
    return info.get("matched") or 0, remote


def ref_locator(pg, entry, label):
    """A Locator for a saved snapshot entry: the original node while it is connected and
    still has the same role and full name (tag and text for generic-clickable); otherwise
    a unique role+exact-name match, only if the pair was unique in the snapshot too.
    Raises NotFound with a message that says what the element is called now."""
    if entry.get("frame"):
        raise DomError(f"{label} is inside an iframe — chromectl acts on the main frame only; "
                       f"open the frame's URL in its own tab to act on it", "bad-args")
    bid0 = entry.get("backendNodeId")
    role = entry.get("role")
    expected_name = _ref_expected_name(entry)
    unique = bool(entry.get("unique"))

    def find():
        loc.refound = False
        cur = _current_ref_identity(pg, bid0, role) if bid0 else None
        if cur and _same_identity(entry, cur):
            hit = ({"tag": cur.get("tag", ""), "name": cur.get("text", "")}
                   if role == CLICKABLE else {"role": role, "name": cur.get("name", expected_name)})
            return bid0, 1, hit
        # Stale: refind only when the snapshot's pair was unique and is still unique now.
        if unique:
            if role == CLICKABLE:
                tag, text = entry.get("tag"), entry.get("text") or expected_name
                if tag and text:
                    try:
                        n, remote = _clickable_matches(pg, tag, text)
                    except Exception:
                        n, remote = 0, None
                    if n == 1:
                        bid2 = pg.backend_of(remote)
                        if bid2:
                            loc.refound = True
                            return bid2, 1, {"tag": tag, "name": text}
            elif role:
                hits = role_matches(pg, role, expected_name, exact=True)
                if len(hits) == 1:
                    loc.refound = True
                    return hits[0][0], 1, {"role": role, "name": _ws(hits[0][1])}
        if cur and cur.get("ignored"):
            now = "its element is no longer in the accessibility tree"
        elif cur:
            if role == CLICKABLE:
                now = f"the element is now {cur.get('tag') or '?'} {cur.get('text', '')[:60]!r}"
            else:
                now = f"the element is now {cur.get('role') or '?'} {cur.get('name', '')!r}"
        else:
            now = ""
        if now:
            raise NotFound(f"{label} is stale — {now}; run `snapshot` again")
        raise NotFound(f"{label} is gone — the page changed; run `snapshot` again")

    loc = Locator(pg, label, find)
    return loc, False


# --------------------------------------------------------------------------
# tree helper
# --------------------------------------------------------------------------
EXPAND_ROLES = ("treeitem", "menuitem", "button", "link")
OPEN_WAIT = 1.0                         # s; a tree that answers a click has done so by then

JS_IN_SCOPE = r"""function(cand) {
  const flatUp = n => n.assignedSlot || n.parentNode || n.host;
  const contains = (root, node) => {
    for (let n = node; n; n = flatUp(n)) if (n === root) return true;
    return false;
  };
  if (contains(this, cand)) return true;
  const doc = this.ownerDocument || document;
  const byId = id => {
    try {
      const r = this.getRootNode && this.getRootNode();
      if (r && r.getElementById) { const e = r.getElementById(id); if (e) return e; }
    } catch (e) {}
    return doc.getElementById(id);
  };
  for (const id of (this.getAttribute('aria-owns') || '').split(/\s+/).filter(Boolean)) {
    const root = byId(id);
    if (root && contains(root, cand)) return true;
  }
  const lvlOf = el => {
    if (!el || el.nodeType !== 1) return null;
    const a = el.getAttribute && el.getAttribute('aria-level');
    if (a) { const n = parseInt(a, 10); if (!isNaN(n)) return n; }
    return null;
  };
  const myLvl = lvlOf(this);
  if (myLvl !== null) {
    let sib = this.nextElementSibling;
    while (sib) {
      const l = lvlOf(sib);
      if (l !== null && l <= myLvl) break;
      if (contains(sib, cand)) return true;
      sib = sib.nextElementSibling;
    }
  }
  return false;
}"""

JS_HAS_CHILDREN = r"""function() {
  const visible = el => {
    if (!el || !el.isConnected || el.nodeType !== 1) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none';
  };
  const isItem = el => {
    const r = ((el.getAttribute && el.getAttribute('role')) || '').toLowerCase();
    return r === 'treeitem' || r.startsWith('menuitem') || r === 'option';
  };
  const doc = this.ownerDocument || document;
  const check = root => {
    const stack = [root];
    while (stack.length) {
      const n = stack.pop();
      for (const c of n.children) {
        if (isItem(c) && visible(c)) return true;
        stack.push(c);
      }
      if (n.shadowRoot) for (const c of n.shadowRoot.children) {
        if (isItem(c) && visible(c)) return true;
        stack.push(c);
      }
    }
    return false;
  };
  for (const id of (this.getAttribute('aria-owns') || '').split(/\s+/).filter(Boolean)) {
    const root = doc.getElementById(id);
    if (!root) continue;
    if (isItem(root) && visible(root)) return true;
    if (check(root)) return true;
  }
  const ownStack = [this];
  while (ownStack.length) {
    const n = ownStack.pop();
    for (const c of n.children) {
      if (isItem(c) && visible(c)) return true;
      ownStack.push(c);
    }
    if (n.shadowRoot) for (const c of n.shadowRoot.children) {
      if (isItem(c) && visible(c)) return true;
      ownStack.push(c);
    }
  }
  const lvl = parseInt(this.getAttribute('aria-level') || '', 10);
  if (!isNaN(lvl)) {
    let sib = this.nextElementSibling;
    while (sib) {
      const sl = parseInt(sib.getAttribute('aria-level') || '', 10);
      if (!isNaN(sl) && sl <= lvl) break;
      if (isItem(sib) && visible(sib)) return true;
      if (visible(sib) && sib.querySelector &&
          sib.querySelector('[role=treeitem],[role=menuitem],[role=option]')) return true;
      sib = sib.nextElementSibling;
    }
  }
  return false;
}"""

JS_TOGGLE = r"""function() {
  const visible = el => {
    if (!el || !el.isConnected || el.nodeType !== 1) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none';
  };
  const ARROW = /^[\s\u25b2-\u25b5\u25b6-\u25c5\u2190-\u21ff\u2023\u00b7\u2022\u25b8\u25be\u25c0\u25c2\u25c4+\u2212-]+$/;
  const ownText = el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
  const isControlLike = el => {
    const tag = el.tagName;
    if (['BUTTON', 'INPUT', 'SELECT', 'TEXTAREA', 'OPTION', 'SUMMARY'].includes(tag)) return true;
    const r = ((el.getAttribute && el.getAttribute('role')) || '').toLowerCase();
    if (r === 'button' || r === 'checkbox' || r === 'switch') return true;
    const al = ((el.getAttribute && el.getAttribute('aria-label')) || '').toLowerCase();
    if (/\b(toggle|expand|collapse|arrow|chevron)\b/.test(al)) return true;
    const cls = typeof el.className === 'string' ? el.className.toLowerCase() : '';
    return /\b(arrow|toggle|expander|chevron|caret|icon)\b/.test(cls);
  };
  const found = [];
  const walk = el => {
    const kids = el.shadowRoot ? [...el.shadowRoot.children, ...el.children] : [...el.children];
    for (const c of kids) {
      if (!visible(c)) continue;
      const txt = ownText(c);
      if (isControlLike(c) || (txt && txt.length <= 3 && ARROW.test(txt))) {
        if (!found.includes(c)) found.push(c);
      }
      walk(c);
    }
  };
  walk(this);
  const real = found.find(c => c.tagName === 'BUTTON'
    || ((c.getAttribute('role') || '').toLowerCase() === 'button'));
  return real || found[0] || null;
}"""


def _in_scope(pg, scope_bid, cand_bid):
    try:
        return bool(pg.call_on(scope_bid, JS_IN_SCOPE, ("node", cand_bid)))
    except Exception:
        return False


def _scope_level(pg, bid):
    try:
        return pg.call_on(bid, "function(){const a=this.getAttribute('aria-level');"
                               "if(a===null)return null;const n=parseInt(a,10);"
                               "return isNaN(n)?null:n}")
    except Exception:
        return None


def _aria_expanded(pg, bid):
    try:
        return pg.call_on(bid, "function(){const v=this.getAttribute('aria-expanded');"
                               "return v===null?null:v==='true'}")
    except Exception:
        return None


def _has_children(pg, bid):
    try:
        return bool(pg.call_on(bid, JS_HAS_CHILDREN))
    except Exception:
        return False


def _find_toggle_bid(pg, bid):
    try:
        remote = pg.call_on_remote(bid, JS_TOGGLE)
        return pg.backend_of(remote)
    except Exception:
        return None


class _ItemScope:
    """The last matched tree item, re-findable after the page re-renders its rows."""

    def __init__(self, pg, bid, role, name, parent=None, level=None):
        self.pg, self.bid, self.role, self.name = pg, bid, role, name
        self.parent, self.level = parent, level

    def resolve(self):
        if self.bid is not None and _connected(self.pg, self.bid):
            return self.bid
        parent_bid = self.parent.resolve() if self.parent is not None else None
        if self.parent is not None and parent_bid is None:
            return None
        hits = [h for h in role_matches(self.pg, self.role, self.name, exact=True)
                if _has_box(self.pg, h[0])]
        if parent_bid is not None:
            hits = [h for h in hits if _in_scope(self.pg, parent_bid, h[0])]
        if self.level is not None:
            same = [h for h in hits if _scope_level(self.pg, h[0]) == self.level]
            hits = same or hits
        if not hits:
            return None
        self.bid = hits[0][0]
        return self.bid


def _segment_match(pg, seg, scope_bid):
    """Best AX node for one path segment: an exact (folded) name beats a substring even
    across roles, and with a scope only nodes inside that item's tree branch count."""
    exact, sub = {}, {}
    for role in EXPAND_ROLES:
        for bid, name, props in role_matches(pg, role, seg):
            if bid == scope_bid or not _has_box(pg, bid):
                continue
            if scope_bid is not None and not _in_scope(pg, scope_bid, bid):
                continue
            group = exact if _fold(name) == _fold(seg) else sub
            group.setdefault(role, []).append((bid, name, props))
    for group in (exact, sub):
        for role in EXPAND_ROLES:
            hits = group.get(role)
            if hits:
                return role, hits[0]
    return None, None


def _expand_scroller(pg, scope_bid):
    try:
        pg.enable("DOM")
        if scope_bid is not None:
            remote = pg.call_on_remote(scope_bid, JS_SCROLL_PARENT)
        else:
            remote = pg.eval("__cx.treeScroller()", by_value=False)
        return pg.backend_of(remote)
    except Exception:
        return None


def _scroller_point(pg, bid):
    try:
        if (pg.call_on(bid, JS_DESC) or "") == "page":
            vw, vh = _viewport(pg)
            return (vw / 2, vh / 2) if vw and vh else None
        pt = _quad(pg, bid)
        if pt is None:
            try:
                pg.c.call("DOM.scrollIntoViewIfNeeded", {"backendNodeId": bid})
            except Exception:
                pass
            pt = _quad(pg, bid)
        return pt
    except Exception:
        return None


JS_LOADING = r"""function() {
  const own = this.closest('[aria-busy=true]') || this.querySelector('[aria-busy=true],[role=progressbar]');
  if (own) return true;
  return [...this.querySelectorAll('*')].concat(this).some(el => typeof el.className === 'string'
    && /(^|[\s_-])(loading|spinner|spin)([\s_-]|$)/i.test(el.className) && el.getClientRects().length > 0);
}"""


def _is_loading(pg, bid):
    try:
        return bool(pg.call_on(bid, JS_LOADING))
    except Exception:
        return False


def _wait_item_open(pg, scope, had_children, deadline):
    """Did the item open? A short wait, for one that needs another gesture; as long as the
    level has, for one that shows it is loading: a second gesture would close it again."""
    end = min(deadline, time.time() + OPEN_WAIT)
    while True:
        bid = scope.resolve()
        if bid is not None:
            if _aria_expanded(pg, bid) is True:
                return True, bid
            if not had_children and _has_children(pg, bid):
                return True, bid
        if time.time() >= end:
            if time.time() >= deadline or bid is None or not _is_loading(pg, bid):
                return False, bid
        time.sleep(0.05)


def _remaining_ms(deadline):
    return int(max(1.0, (deadline - time.time()) * 1000))


def expand_path(pg, segments, timeout_ms):
    """Open a menu tree level by level: each segment is found under the previous one;
    a collapsed item is opened (click, then its toggle child, then ArrowRight), an open
    one left alone, the last one clicked once on its own row. Returns the steps taken.
    Raises NotFound naming the segment that never appeared (or the item that did not open)."""
    steps, scope = [], None
    for k, seg in enumerate(segments):
        last = k == len(segments) - 1
        deadline = time.time() + timeout_ms / 1000
        role = hit = None
        scroller_bid, scroll_done = None, False
        while True:
            scope_bid = scope.resolve() if scope is not None else None
            if scope is None or scope_bid is not None:
                role, hit = _segment_match(pg, seg, scope_bid)
            if hit:
                break
            if time.time() >= deadline:
                break
            if not scroll_done:
                if scroller_bid is None:
                    scroller_bid = _expand_scroller(pg, scope_bid)
                moved = False
                info = {}
                if scroller_bid is not None:
                    try:
                        info = pg.call_on(scroller_bid, JS_SCROLL_INFO) or {}
                    except Exception:
                        scroller_bid, info = None, {}
                if info:
                    maxy, maxx = info.get("maxY", 0), info.get("maxX", 0)
                    py, px = info.get("y", 0), info.get("x", 0)
                    dx = dy = 0
                    if maxy > py + 0.5:
                        dy = max(30, min((info.get("ch") or 300) * 0.85, maxy - py))
                    elif maxx > px + 0.5:
                        dx = max(30, min((info.get("cw") or 300) * 0.85, maxx - px))
                    else:
                        scroll_done = True
                    if dx or dy:
                        pt = _scroller_point(pg, scroller_bid)
                        if pt is not None:
                            _wheel(pg, pt[0], pt[1], dx=dx, dy=dy)
                            _settle(pg, scroller_bid, quiet=0.04, timeout=0.5)
                            moved = True
                        else:
                            scroll_done = True
                if moved:
                    continue
            time.sleep(POLL)
        if not hit:
            where = f" under {segments[k - 1]!r}" if k else ""
            raise NotFound(f"no tree/menu item named {seg!r}{where}")
        bid, name, props = hit
        level = props.get("level")
        try:
            level = int(level) if level is not None else _scope_level(pg, bid)
        except (TypeError, ValueError):
            level = _scope_level(pg, bid)
        expanded = props.get("expanded")
        if isinstance(expanded, str):
            expanded = expanded == "true"
        exp_attr = _aria_expanded(pg, bid)
        if exp_attr is not None:
            expanded = exp_attr
        loc = by_backend(pg, bid, f"{role} {name!r}")
        cur_scope = _ItemScope(pg, bid, role, name, parent=scope, level=level)
        if last:
            click(pg, loc, _remaining_ms(deadline))
            steps.append({"segment": seg, "role": role, "name": name,
                          "action": "clicked", "via": "click"})
        elif expanded is True:
            steps.append({"segment": seg, "role": role, "name": name,
                          "action": "already-expanded"})
        else:
            action, via = "clicked", "click"
            if expanded is False:
                had = _has_children(pg, bid)
                click(pg, loc, _remaining_ms(deadline))
                ok, new_bid = _wait_item_open(pg, cur_scope, had, deadline)
                if ok:
                    action, via = "expanded", "click"
                    if new_bid:
                        cur_scope.bid = new_bid
                else:
                    tb = _find_toggle_bid(pg, cur_scope.resolve() or bid)
                    if tb is not None:
                        tloc = by_backend(pg, tb, f"toggle for {name!r}")
                        click(pg, tloc, _remaining_ms(deadline))
                        ok, new_bid = _wait_item_open(pg, cur_scope, had, deadline)
                        if ok:
                            action, via = "expanded", "toggle"
                            if new_bid:
                                cur_scope.bid = new_bid
                    if action != "expanded":
                        cur = cur_scope.resolve() or bid
                        try:
                            pg.c.call("DOM.focus", {"backendNodeId": cur})
                        except Exception:
                            pass
                        key(pg, "ArrowRight")
                        ok, new_bid = _wait_item_open(pg, cur_scope, had, deadline)
                        if ok:
                            action, via = "expanded", "key"
                            if new_bid:
                                cur_scope.bid = new_bid
                    if action != "expanded":
                        raise NotFound(f"{role} {name!r} did not open "
                                       f"(tried click, toggle and ArrowRight)")
            else:
                click(pg, loc, _remaining_ms(deadline))
            steps.append({"segment": seg, "role": role, "name": name,
                          "action": action, "via": via})
        scope = cur_scope if (role == "treeitem" or level is not None) else None
    return steps
