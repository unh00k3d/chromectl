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

from .session import CDPTimeout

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


class NoFrame(NotFound):
    """--frame names no (visible) frame, or not yet. `hidden`: there is one, but not on show."""
    hidden = False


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
    let cands = [], rank = 2;
    for (let ri = 0; ri < ranks.length; ri++) {
      const inn = innermost(ranks[ri]);
      if (inn.length) { cands = inn; rank = ri; break; }
    }
    const vis = cands.filter(visible);
    const chosen = vis[0] || cands[0] || null;
    __cx.lastMatch = {matched: cands.length, hit: elInfo(chosen), rank, visible: vis.length > 0};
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
    __cx.lastMatch = {matched: els.length, hit: elInfo(chosen), rank: 0, visible: vis.length > 0};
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
    __cx.lastMatch = {matched: els.length, hit: elInfo(chosen), rank: 0, visible: elInfo(chosen) !== null};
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
  // Grids that hold only the rows around the scroll position. The sign is empty space: more of
  // it above, below and between the rows than the scroller shows at a time.
  function virtualGrids() {
    const FIGURES = 'img, svg, canvas, iframe, video, object, embed, input, textarea, select';
    const rowOf = el => el.closest('tr, [role=row]');
    const groups = new Map(), out = [];
    for (const el of allElements(document)) {
      if (el.tagName !== 'TR' && el.getAttribute('role') !== 'row') continue;
      const grid = el.closest('table, [role=table], [role=grid], [role=treegrid]') || el.closest('[role=rowgroup]');
      if (!grid || !visible(el)) continue;
      if (!groups.has(grid)) groups.set(grid, []);
      const b = el.getBoundingClientRect();
      groups.get(grid).push({el, top: b.top, bottom: b.bottom, text: el.textContent.trim().length,
        head: !!el.querySelector('th, [role=columnheader]') && !el.querySelector('td, [role=gridcell], [role=cell]')});
    }
    for (const [grid, all] of groups) {
      let rows = all.filter(r => r.text && !r.head), box = null;
      if (!rows.length) continue;
      for (let n = flatParent(rows[rows.length - 1].el); n && !box; n = flatParent(n)) {
        if (n === document.body || n === document.documentElement) break;
        if (n.nodeType === 1 && n.scrollHeight > n.clientHeight + 1
            && /^(auto|scroll|overlay)$/.test(getComputedStyle(n).overflowY)) box = n;
      }
      rows = rows.filter(r => !box || box.contains(r.el));
      const tall = r => r.bottom - r.top;
      const usual = rows.map(tall).sort((a, b) => a - b)[rows.length >> 1];
      const much = 3 * usual;                             // more than spacing, or an empty row
      // The space belongs to the grid as far up as nothing else is in it: the spacer may be a
      // row, an element around the table or one beside it.
      const mine = new Set(all.map(r => r.el));
      const onlyRows = n => {
        const own = all.filter(r => n.contains(r.el) && !mine.has(rowOf(r.el.parentElement || r.el)));
        return n.textContent.replace(/\s/g, '').length
            === own.reduce((sum, r) => sum + r.el.textContent.replace(/\s/g, '').length, 0)
          && ![...n.querySelectorAll(FIGURES)].some(f =>
            !mine.has(rowOf(f)) && f.getBoundingClientRect().height > much);
      };
      let space = rows[0].el.parentElement;
      while (space && !space.contains(rows[rows.length - 1].el)) space = space.parentElement;
      while (space && space !== box) {
        const up = space.parentElement;
        if (!up || up === document.body || up === document.documentElement || !onlyRows(up)) break;
        space = up;
      }
      if (!space) continue;
      const b = space.getBoundingClientRect();
      const top = space === box ? b.top + box.clientTop - box.scrollTop : b.top;
      const height = space === box ? box.scrollHeight : Math.max(b.height, space.scrollHeight);
      let end = top, missing = 0;
      const filled = r => r.text || tall(r) <= much || r.el.querySelector(FIGURES);
      for (const r of all.filter(r => space.contains(r.el) && filled(r)).sort((a, b) => a.top - b.top)) {
        if (r.top - end > much) missing += r.top - end;
        end = Math.max(end, r.bottom);
      }
      if (top + height - end > much) missing += top + height - end;
      if (missing <= (box ? box.clientHeight : window.innerHeight)) continue;
      const told = parseInt((grid.closest('[aria-rowcount]') || grid).getAttribute('aria-rowcount'), 10);
      const mean = rows.reduce((sum, r) => sum + tall(r), 0) / rows.length;
      // a row to scroll by: not at the edge of the scroller, where a header may lie over it
      const view = box ? box.getBoundingClientRect() : {top: 0, bottom: window.innerHeight};
      const seen = rows.filter(r => r.bottom > view.top && r.top < view.bottom);
      const pick = seen.length ? seen : rows;
      out.push({rows: rows.length, element: pick[pick.length >> 1].el,
                approxTotal: told > 0 ? told : rows.length + Math.round(missing / mean)});
    }
    __cx.lastGrids = out.map(g => g.element);
    return out.map(g => ({rows: g.rows, approxTotal: g.approxTotal}));
  }
  return {
    bySelector: selectorFind,
    byText: (t, exact) => textFind(t, exact),
    byClickable: clickableFind,
    anyVisibleSelector: sel => selectAll(document, sel).some(visible),
    anyVisibleText: t => textMatches(t).some(visible),
    visible, hitAt, elInfo,
    scrollAt, treeScroller, textInView, virtualGrids,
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
# With `controls` (the ARIA roles in CONTROLS) the point is for a press: a table row is not one
# thing to press, so a control between the two is in the way: {ok: false, cover, control: true}.
JS_HIT_OF = r"""
  const cxIsRow = el => el.tagName === 'TR' || (el.getAttribute('role') || '').trim().toLowerCase() === 'row';
  const cxIsControl = (el, controls) => el.nodeType === 1 && (
    el.matches('a[href], area[href], button, input, select, textarea, summary, iframe, audio[controls], '
               + 'video[controls], [contenteditable]:not([contenteditable=false])')
    || (el.tagName === 'LABEL' && !!el.control)
    || controls.includes((el.getAttribute('role') || '').trim().toLowerCase()));
  const cxHitOf = (el, t, controls) => {
    const flatUp = n => n.assignedSlot || n.parentNode || n.host;
    let control = null;
    for (let n = el; n; n = flatUp(n)) {
      if (n === t) {
        if (!control) return {ok: true};
        return {ok: false, control: true, cover: control.tagName.toLowerCase() + (control.id ? '#' + control.id : '')};
      }
      if (controls && !control && cxIsRow(t) && cxIsControl(n, controls)) control = n;
    }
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

JS_HIT = "function(x, y, controls) {" + JS_HIT_OF + r"""
  // What a real click at (x, y) would land on: elementFromPoint, drilled through open
  // shadow roots. (DOM.getNodeForLocation misreports hits on scrolled pages.)
  let el = document.elementFromPoint(x, y);
  while (el && el.shadowRoot) {
    const inner = el.shadowRoot.elementFromPoint(x, y);
    if (!inner || inner === el) break;
    el = inner;
  }
  return cxHitOf(el, this, controls);
}"""

# The page can move something over the target between the hit test and the press. So check the
# press itself, as it arrives: one that would go elsewhere is held back from the page, whole.
# It ends by itself, should we die in between.
JS_GUARD = "function(controls) {" + JS_HIT_OF + r"""
  const types = ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click', 'dblclick',
                 'auxclick', 'contextmenu'];
  const g = {hit: null};
  const on = ev => {
    if (!ev.isTrusted) return;
    if (!g.hit) g.hit = cxHitOf(ev.composedPath()[0], this, controls);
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

# The part of `box` ([x0, y0, x1, y1]) that the boxes around `el` leave visible. `folded` on it:
# one of them has no height or width of its own, so no scrolling brings the element out.
JS_CLIP = r"""
  const cxClip = (el, box) => {
    let [x0, y0, x1, y1] = box, pos = getComputedStyle(el).position, folded = false;
    for (let n = el.assignedSlot || el.parentNode || el.host; n; n = n.assignedSlot || n.parentNode || n.host) {
      if (n.nodeType !== 1 || n === document.body || n === document.documentElement) continue;
      if (pos === 'fixed') break;       // no box around it clips it
      const cs = getComputedStyle(n);
      if (pos === 'absolute' && cs.position === 'static') continue;
      pos = cs.position;
      if (cs.overflowX === 'visible' && cs.overflowY === 'visible' || cs.display === 'inline'
          || cs.display === 'contents') continue;
      if (!n.clientWidth || !n.clientHeight) folded = true;
      const b = n.getBoundingClientRect(), x = b.left + n.clientLeft, y = b.top + n.clientTop;
      x0 = Math.max(x0, x); x1 = Math.min(x1, x + n.clientWidth);
      y0 = Math.max(y0, y); y1 = Math.min(y1, y + n.clientHeight);
    }
    return Object.assign([x0, y0, x1, y1], {folded});
  };
"""

# Where to click a table row: in its middle, or in the middle of one of its cells, the nearest
# first. For a press only where no control lies, anywhere in the row if need be: {only: points},
# or 'controls' when the row has no such place.
JS_CELL_POINTS = r"""
  const cxCellPoints = (row, controls, press) => {
    const vw = document.documentElement.clientWidth || window.innerWidth;
    const vh = document.documentElement.clientHeight || window.innerHeight;
    const hit = """ + JS_HIT + r""";
    const boxOf = () => {               // what one sees of the row
      const r = row.getBoundingClientRect(), c = cxClip(row, [0, 0, vw, vh]);
      const b = [Math.max(r.left, c[0]), Math.max(r.top, c[1]), Math.min(r.right, c[2]), Math.min(r.bottom, c[3])];
      return b[2] - b[0] >= 1 && b[3] - b[1] >= 1 ? b : null;
    };
    const cells = [...row.querySelectorAll('td, th, [role=cell], [role=gridcell], [role=rowheader], [role=columnheader]')]
      .filter(el => el.closest('tr, [role=row]') === row);
    const middles = box => {
      const mid = [(box[0] + box[2]) / 2, (box[1] + box[3]) / 2], pts = [];
      for (const el of cells) {
        const r = el.getBoundingClientRect();
        const x0 = Math.max(r.left, box[0]), x1 = Math.min(r.right, box[2]);
        const y0 = Math.max(r.top, box[1]), y1 = Math.min(r.bottom, box[3]);
        if (x1 - x0 >= 1 && y1 - y0 >= 1) pts.push([(x0 + x1) / 2, (y0 + y1) / 2]);
      }
      const far = p => Math.hypot(p[0] - mid[0], p[1] - mid[1]);
      return [mid, ...pts.sort((a, b) => far(a) - far(b))];
    };
    const free = pts => pts.filter(p => hit.call(row, p[0], p[1], controls).ok);
    const box = boxOf();
    if (!box) return null;
    const pts = middles(box);
    if (!press) return pts.slice(0, 8);
    let ok = free(pts);
    const spots = [];
    if (!ok.length) {                   // between the controls: gaps, padding
      for (const y of [.5, .15, .85])
        for (let i = 0; i < 24; i++)
          spots.push([box[0] + (box[2] - box[0]) * (i + .5) / 24, box[1] + (box[3] - box[1]) * y]);
      ok = free(spots);
    }
    if (!ok.length) {                   // or in a cell that is scrolled out of the box
      const all = [...pts, ...spots].map(p => hit.call(row, p[0], p[1], controls));
      if (!all.every(h => h.control)) return {only: pts.slice(0, 8)};     // covered: say by what
      const holds = root => [...root.querySelectorAll('*')].some(el =>
        cxIsControl(el, controls) || (el.shadowRoot && holds(el.shadowRoot)));
      const away = cells.find(el => el.getClientRects().length && !cxIsControl(el, controls) && !holds(el));
      if (away) {
        away.scrollIntoView({block: 'nearest', inline: 'nearest', behavior: 'instant'});
        ok = free(middles(boxOf() || box));
      }
    }
    return ok.length ? {only: ok.slice(0, 8)} : 'controls';
  };
"""

JS_ROW_POINTS = "function(controls, press) {" + JS_HIT_OF + JS_CLIP + JS_CELL_POINTS + r"""
  const role = (this.getAttribute('role') || '').toLowerCase();
  if (cxIsRow(this)) return cxCellPoints(this, controls, press);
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

JS_FOCUS_TARGET = "function() {" + JS_INPUT_HELPERS + r"""
  try { this.focus(); } catch (e) {}
  const active = cxDeepActive(this.ownerDocument || document);
  return {notFound: false, target: cxDesc(this), took: cxInChain(active, this),
          active: cxDesc(active), editable: cxEditable(active)};
}"""

JS_FOCUS_STATE = "function() {" + JS_INPUT_HELPERS + r"""
  const a = cxDeepActive(this.ownerDocument || document);
  return {took: cxInChain(a, this), active: cxDesc(a), editable: cxEditable(a)};
}"""


# --------------------------------------------------------------------------
# page handle
# --------------------------------------------------------------------------
JS_FRAME_VISIBLE = r"""function() {
  if (!this.isConnected) return {ok: false, visible: false, width: 0, height: 0};
  const r = this.getBoundingClientRect(), s = getComputedStyle(this);
  const vis = r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden'
              && s.visibility !== 'collapse'
              && (this.checkVisibility ? this.checkVisibility() : true);
  return {ok: true, visible: vis, width: r.width, height: r.height};
}"""

FRAME_MIN = (20, 10)


class Page:
    """One frame of a tab: its own isolated world, DOM/AX endpoint and session."""

    def __init__(self, c, session_id=None, frame_id=None, parent=None):
        self.c = c
        self.session_id = session_id
        self.frame_id = frame_id
        self.parent = parent
        self.main_pg = self
        self.session_root = self
        self._ctx = None
        self._enabled = []
        self._info = {}
        self.owner_bid = None           # the iframe element, a node of the parent's session
        self.elem_id = ""
        self._frames_cache = None       # these four: main frame only
        self._frames_at = 0.0
        self._silent = []               # iframe elements whose frame did not answer
        self._session_roots = {}

    # -- plumbing --
    def enable(self, domain):
        if self.session_root is not self:       # domains belong to the session, not the frame
            return self.session_root.enable(domain)
        if (domain == "Page" and self.session_id is None
                and getattr(self.c, "_page_enabled", False)):
            return                      # the connection keeps Page enabled for its whole life
        if domain not in self._enabled:
            self.c.call(f"{domain}.enable", session_id=self.session_id)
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
                self.c.call(f"{d}.disable", session_id=self.session_id, timeout=0.5)
            except Exception:
                pass
        self._enabled = []
        if self.parent is None:
            for f in self._session_roots.values():
                if f is not self:
                    f.close()
        try:
            self.c.call("Runtime.releaseObjectGroup", {"objectGroup": WORLD},
                        session_id=self.session_id, timeout=0.5)
        except Exception:
            pass

    def ensure_frame_id(self):
        if self.frame_id is None:
            ft = self.c.call("Page.getFrameTree", session_id=self.session_id)["frameTree"]
            self.frame_id = ft["frame"]["id"]
            self._info = dict(ft["frame"])
        return self.frame_id

    def world(self):
        if self._ctx is None:
            frame = self.ensure_frame_id()
            self._ctx = self.c.call("Page.createIsolatedWorld",
                                    {"frameId": frame, "worldName": WORLD},
                                    session_id=self.session_id)["executionContextId"]
            r = self.c.call("Runtime.evaluate", {"expression": JS_LIB + "; true",
                                                 "contextId": self._ctx},
                            session_id=self.session_id)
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
                                                 "objectGroup": WORLD},
                            session_id=self.session_id)
            if "exceptionDetails" in r:
                raise JSError(_exc_text(r["exceptionDetails"]))
            return r["result"]
        res = self._retry(go)
        return res.get("value") if by_value else res

    def document_object(self):
        """Object id of a same-process frame's document in the page's own world, or None."""
        if self.parent is None or self.session_root is self or self.owner_bid is None:
            return None
        try:
            self.parent.enable("DOM")
            oid = self.c.call("DOM.resolveNode", {"backendNodeId": self.owner_bid},
                              session_id=self.parent.session_id)["object"]["objectId"]
            r = self.c.call("Runtime.callFunctionOn", {
                "functionDeclaration": "function(){ return this.contentDocument; }",
                "objectId": oid, "returnByValue": False},
                session_id=self.parent.session_id)
            return (r.get("result") or {}).get("objectId")
        except Exception:
            return None

    def eval_document(self, fn_src):
        """Run `fn_src(document)` in the page's own world (for page-defined properties)."""
        doc_oid = self.document_object()
        if doc_oid:
            r = self.c.call("Runtime.callFunctionOn", {
                "functionDeclaration": f"function(){{ return ({fn_src})(this); }}",
                "objectId": doc_oid, "returnByValue": True, "awaitPromise": True},
                session_id=self.parent.session_id)
            if "exceptionDetails" in r:
                raise JSError(_exc_text(r["exceptionDetails"]))
            return r["result"].get("value")
        return self.eval(f"({fn_src})(document)", own_world=False)

    def _object(self, backend_id):
        return self.c.call("DOM.resolveNode", {"backendNodeId": backend_id, "objectGroup": WORLD,
                                               "executionContextId": self.world()},
                           session_id=self.session_id)["object"]["objectId"]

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
            r = self.c.call("Runtime.callFunctionOn", {"functionDeclaration": fn_src,
                                                        "objectId": oid, "arguments": argv,
                                                        "returnByValue": return_by_value,
                                                        "awaitPromise": True},
                            session_id=self.session_id)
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
        return self.c.call("DOM.describeNode", {"objectId": oid},
                           session_id=self.session_id)["node"]["backendNodeId"]

    def url(self):
        try:
            return self.eval("location.href") or self._info.get("url") or ""
        except Exception:
            return self._info.get("url") or ""

    def display_url(self):
        return self._info.get("url") or self.url()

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

    # -- frames --
    def frames(self, refresh=True, ttl=0.0, visible_only=False, frame_sub=None):
        """This frame and all descendant frames, in document order. `frame_sub` (--frame)
        picks frames inside the page by URL, name or id, and raises NotFound without one."""
        root = self.main_pg or self
        now = time.time()
        if not refresh and ttl and root._frames_cache and now - root._frames_at < ttl:
            frames = root._frames_cache
        else:
            frames = _build_frames(root)
            root._frames_cache = frames
            root._frames_at = now
        if self is not root:
            mine = next((f for f in frames if f.frame_id == self.frame_id
                         and f.session_id == self.session_id), None)
            frames = _descendants_of(frames, mine) if mine is not None else [self]
        if frame_sub:
            inner = [f for f in frames if f.parent is not None]
            frames = [f for f in inner if f._matches_frame(frame_sub)]
            if not frames:
                urls = ", ".join((f.display_url() or "no url")[:80] for f in inner[:5])
                raise NoFrame(f"no frame matches {frame_sub!r} "
                              f"({'the page has: ' + urls if urls else 'the page has no frames'})")
        if visible_only:
            seen = {}
            frames = [f for f in frames if f.usable(seen)]
            if frame_sub and not frames:
                e = NoFrame(f"the frame matching {frame_sub!r} is hidden")
                e.hidden = True
                raise e
        return frames

    def visible_frames(self, ttl=0.0, frame_sub=None):
        return self.frames(refresh=(ttl <= 0), ttl=ttl, visible_only=True, frame_sub=frame_sub)

    def silent_frames(self, frame_sub=None):
        """URLs of iframes on show whose frame did not answer when the frames were last
        listed (its process is busy, or could not be attached to): what they hold is unknown."""
        q = _fold(frame_sub or "")
        out = []
        for parent, o in (self.main_pg or self)._silent:
            if not any(q in _fold(o[k] or "") for k in ("src", "name", "id", "frameId")):
                continue
            try:
                st = parent.call_on(o["backend"], JS_FRAME_VISIBLE) or {}
            except (ConnectionError, TimeoutError):
                raise
            except Exception:
                continue                    # the iframe itself is gone
            if _on_show(st) and parent.usable():
                out.append(o["src"] or "no url")
        return out

    def _matches_frame(self, sub):
        q = _fold(sub)
        return any(q in _fold(str(b)) for b in (self._info.get("url"), self._info.get("name"),
                                               self.elem_id, self.frame_id) if b)

    def usable(self, seen=None):
        """Not hidden and not a tiny tracking frame, and no ancestor is either."""
        if self.parent is None:
            return True
        seen = {} if seen is None else seen
        if self not in seen:
            seen[self] = self.parent.usable(seen) and self._shown()
        return seen[self]

    def _shown(self):
        try:
            st = self.parent.call_on(self.owner_bid, JS_FRAME_VISIBLE) or {}
        except (ConnectionError, TimeoutError):
            raise
        except Exception:
            return False                    # the iframe has just gone
        return _on_show(st)

    # -- geometry: main = origin + scale * local, both in CSS px of a viewport --
    def _view(self):
        """(ox, oy, sx, sy, w, h) of this frame's viewport in the main one. The scale is that
        of CSS transforms on the iframe and around it."""
        if self.parent is None:
            vw, vh = _main_viewport(self)
            return 0.0, 0.0, 1.0, 1.0, float(vw or 0), float(vh or 0)
        self.parent.enable("DOM")
        q = self.c.call("DOM.getBoxModel", {"backendNodeId": self.owner_bid},
                        session_id=self.parent.session_id)["model"]["content"]
        x, y = min(q[0::2]), min(q[1::2])       # in the viewport of the parent's session
        w, h = max(q[0::2]) - x, max(q[1::2]) - y
        inner = self.eval("[innerWidth, innerHeight]") or [0, 0]
        sx = w / inner[0] if inner[0] and abs(w - inner[0]) > 1 else 1.0
        sy = h / inner[1] if inner[1] and abs(h - inner[1]) > 1 else 1.0
        ox, oy, px, py = self.parent.session_root._view()[:4]
        return ox + x * px, oy + y * py, sx * px, sy * py, w * px, h * py

    def to_local(self, x, y):
        """A point of the main viewport in this frame's own one."""
        if self.parent is None:
            return x, y
        ox, oy, sx, sy = self._view()[:4]
        return (x - ox) / sx, (y - oy) / sy

    def to_main(self, x, y):
        if self.parent is None:
            return x, y
        ox, oy, sx, sy = self._view()[:4]
        return ox + x * sx, oy + y * sy

    def visible_clip_main(self):
        """(x0, y0, x1, y1) visible part of this frame in main CSS px, or None."""
        try:
            x, y, _, _, w, h = self._view()
        except (ConnectionError, TimeoutError):
            raise
        except Exception:
            return None
        if not w or not h:
            return None
        if self.parent is None:
            return x, y, x + w, y + h
        clip = self.parent.visible_clip_main()
        if clip is None:
            return None
        x0, y0 = max(x, clip[0]), max(y, clip[1])
        x1, y1 = min(x + w, clip[2]), min(y + h, clip[3])
        return (x0, y0, x1, y1) if x1 - x0 >= 0.5 and y1 - y0 >= 0.5 else None


def _on_show(st):
    return bool(st.get("visible") and st["width"] >= FRAME_MIN[0] and st["height"] >= FRAME_MIN[1])


def _descendants_of(frames, frame):
    out = []
    for f in frames:
        p = f
        while p is not None and p is not frame:
            p = p.parent
        if p is frame:
            out.append(f)
    return out


def _main_viewport(pg):
    try:
        vp = pg.c.call("Page.getLayoutMetrics").get("cssLayoutViewport", {})
        return vp.get("clientWidth") or None, vp.get("clientHeight") or None
    except Exception:
        return None, None


JS_HAS_FRAMES = r"""(() => {
  const any = root => {
    if (root.querySelector('iframe,frame')) return true;
    for (const el of root.querySelectorAll('*')) if (el.shadowRoot && any(el.shadowRoot)) return true;
    return false;
  };
  return any(document);
})()"""


def _walk_frame_tree(tree, parent_id, session_id, descs):
    def walk(ft, parent_id):
        f = ft.get("frame") or {}
        fid = f.get("id")
        if not fid:
            return
        descs[fid] = {"id": fid, "url": f.get("url", ""), "name": f.get("name", ""),
                      "parentId": parent_id, "session": session_id}
        for ch in ft.get("childFrames", []) or []:
            walk(ch, fid)
    walk(tree, parent_id)


def _owner_elements(parent):
    """Ordered iframe elements of a parent frame, with their frame ids and backend ids."""
    parent.enable("DOM")
    js = r"""(() => {
      const out = [];
      const walk = root => {
        for (const el of root.querySelectorAll('*')) {
          if (el.tagName === 'IFRAME' || el.tagName === 'FRAME') out.push(el);
          if (el.shadowRoot) walk(el.shadowRoot);
        }
      };
      walk(document);
      return out;
    })()"""
    remote = parent.eval(js, by_value=False)
    oid = remote.get("objectId")
    if not oid:
        return []
    props = parent.c.call("Runtime.getProperties",
                          {"objectId": oid, "ownProperties": True},
                          session_id=parent.session_id).get("result", [])
    elems = []
    for p in props:
        k = p.get("name", "")
        if not k.isdigit():
            continue
        v = p.get("value") or {}
        eoid = v.get("objectId")
        if eoid:
            elems.append((int(k), eoid))
    elems.sort()
    out = []
    for idx, eoid in elems:
        try:
            node = parent.c.call("DOM.describeNode", {"objectId": eoid},
                                 session_id=parent.session_id)["node"]
        except Exception:
            continue
        attrs = node.get("attributes") or []
        amap = {attrs[i]: attrs[i + 1] for i in range(0, len(attrs) - 1, 2)}
        out.append({"idx": idx, "backend": node.get("backendNodeId"),
                    "frameId": node.get("frameId"), "id": amap.get("id", ""),
                    "name": amap.get("name", ""), "src": amap.get("src", "")})
    return out


def _build_frames(root):
    """The current frames of `root` (the main frame), in document order. A frame that is
    still there keeps its Page, and with it the isolated world."""
    known = {(f.frame_id, f.session_id): f for f in root._frames_cache or []}
    fid = root.ensure_frame_id()
    root._session_roots = {root.session_id: root}
    root._silent = []
    if not root.eval(JS_HAS_FRAMES):
        return [root]
    root.c.attach_children()
    root.c.wait_children(timeout=1.0, quiet=0.1)
    descs = {}
    _walk_frame_tree(root.c.call("Page.getFrameTree")["frameTree"], None, None, descs)
    for sid, info in list(root.c.children.items()):
        if info.get("type") != "iframe":
            continue
        try:
            tree = root.c.call("Page.getFrameTree", session_id=sid, timeout=2.0)["frameTree"]
        except ConnectionError:
            raise
        except Exception:
            continue                    # it has gone, or its process does not answer
        _walk_frame_tree(tree, tree["frame"].get("parentId"), sid, descs)
    kids = {}
    for d in descs.values():
        if d["id"] != fid:
            kids.setdefault(d["parentId"], []).append(d)
    ordered = []

    def visit(frame):
        ordered.append(frame)
        mine = kids.get(frame.frame_id, [])
        # A frame of another process that did not answer is known by its iframe element only.
        if not mine and frame is not root and not frame.eval(JS_HAS_FRAMES):
            return
        owners = {o["frameId"]: o for o in _owner_elements(frame)}
        root._silent += [(frame, o) for fid_, o in owners.items() if fid_ and fid_ not in descs]
        placed = [(owners[d["id"]], d) for d in mine if d["id"] in owners]
        for owner, d in sorted(placed, key=lambda x: x[0]["idx"]):
            sid = d["session"]
            pg = known.get((d["id"], sid)) or Page(root.c, sid, d["id"])
            pg.parent, pg.main_pg = frame, root
            pg.session_root = frame.session_root if sid == frame.session_id else pg
            pg._info, pg.owner_bid, pg.elem_id = d, owner["backend"], owner["id"]
            if pg.session_root is pg:
                root._session_roots[sid] = pg
            visit(pg)

    visit(root)
    return ordered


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
        self.page = pg
        self._pinned = None
        self._pinned_page = None

    def pin(self, bid, page=None):
        """The element has been acted on: stay with it while it is attached. Its own text
        or name may follow the new value, and must not make it look like another one."""
        self._pinned = bid
        self._pinned_page = page or self.page

    def find(self):
        if self._pinned is not None:
            page = self._pinned_page or self.pg
            if _connected(page, self._pinned):
                self.page = page
                return self._pinned
            res = self._find()            # replaced by a re-render; the counts stay
            if res[0] is not None:
                self.page = res[3]
            return res[0]
        self.matches = 0
        self.hit = None
        bid, self.matches, self.hit, page = self._find()
        if page is not None:
            self.page = page
        return bid


def _ask_frames(frames, ask):
    """[(index, frame, ask(frame))]. A frame that vanishes or reloads meanwhile is left out,
    unless none could be asked: then its error is the answer (a mistake in the query)."""
    out, first = [], None
    for idx, f in enumerate(frames):
        try:
            out.append((idx, f, ask(f)))
        except ConnectionError:
            raise
        except Exception as e:
            if f.parent is None:
                raise
            first = first or e
    if first and not out:
        raise first
    return out


def _find_multi(frames, query):
    recs = []
    for idx, f, (bid, info) in _ask_frames(frames, query):
        if not bid:
            continue
        info = info or {}
        rank = int(info.get("rank") or 0)
        vis = 0 if info.get("visible") else 1
        recs.append((rank, vis, idx, bid, info, int(info.get("matched") or 0), f))
    if not recs:
        return None, 0, None, None
    best = min(recs, key=lambda r: (r[0], r[1], r[2]))
    rank, _vis, _idx, bid, info, _m, f = best
    total = sum(r[5] for r in recs if r[0] == rank)
    hit = info.get("hit")
    if f.parent is not None and isinstance(hit, dict):
        hit = dict(hit)
        hit["frame"] = f.display_url()
    return bid, total, hit, f


def by_selector(pg, sel, frame=None):
    import json as _j
    def query(f):
        remote = f.eval(f"__cx.bySelector({_j.dumps(sel)})", by_value=False)
        info = f.eval("__cx.lastMatch") or {}
        return (f.backend_of(remote) if remote else None), info

    def find():
        return _find_multi(pg.visible_frames(ttl=0.25, frame_sub=frame), query)
    return Locator(pg, f"selector {sel!r}", find)


def by_text(pg, text, exact=False, frame=None):
    import json as _j
    def query(f):
        remote = f.eval(f"__cx.byText({_j.dumps(text)}, {'true' if exact else 'false'})",
                        by_value=False)
        info = f.eval("__cx.lastMatch") or {}
        return (f.backend_of(remote) if remote else None), info

    def find():
        return _find_multi(pg.visible_frames(ttl=0.25, frame_sub=frame), query)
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
    if pg.parent is None or pg.session_root is pg:
        root = pg.c.call("DOM.getDocument", {"depth": 0},
                         session_id=pg.session_id)["root"]["backendNodeId"]
        target = {"backendNodeId": root}
    else:
        # a same-process child shares the session: its document needs an objectId
        remote = pg.eval("document", by_value=False)
        target = {"objectId": remote["objectId"]}
    nodes = pg.c.call("Accessibility.queryAXTree", {**target, "role": role},
                      session_id=pg.session_id, timeout=30).get("nodes", [])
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


def by_role(pg, role, name=None, exact=False, nth=None, frame=None):
    def find():
        entries = []
        for fidx, f, nodes in _ask_frames(pg.visible_frames(ttl=0.25, frame_sub=frame),
                                          lambda f: _role_nodes(f, role)):
            for order, (bid, nm, props) in enumerate(nodes):
                r = 0 if name is None else _rank(nm, name, exact)
                if r is not None:
                    entries.append((r, fidx, order, f, bid, nm))
        if not entries:
            return None, 0, None, None
        best = min(e[0] for e in entries)
        hits = sorted([e for e in entries if e[0] == best], key=lambda e: (e[1], e[2]))
        n = len(hits)
        if nth is not None:
            if nth >= n:
                return None, n, None, None
            _, _, _, f, bid, nm = hits[nth]
            hit = {"role": role, "name": _ws(nm)}
            if f.parent is not None:
                hit["frame"] = f.display_url()
            return bid, n, hit, f
        chosen = None
        for _, _, _, f, bid, nm in hits:
            if _is_visible(f, bid):
                chosen = (f, bid, nm)
                break
        if chosen is None:
            chosen = (hits[0][3], hits[0][4], hits[0][5])
        f, bid, nm = chosen
        hit = {"role": role, "name": _ws(nm)}
        if f.parent is not None:
            hit["frame"] = f.display_url()
        return bid, n, hit, f
    return Locator(pg, f"role={role} name={name!r}", find)


def by_backend(pg, bid, desc, hit=None):
    def find():
        try:
            st = pg.call_on(bid, "function(){return this.isConnected}")
        except Exception:
            return None, 0, None, pg
        if not st:
            return None, 0, None, pg
        h = dict(hit) if isinstance(hit, dict) else hit
        if pg.parent is not None and isinstance(h, dict):
            h.setdefault("frame", pg.display_url())
        return bid, 1, h, pg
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


def _scroll_chain_into(frame, bid):
    """Scroll the element into view in its own frame, then each iframe into view upwards."""
    try:
        frame.c.call("DOM.scrollIntoViewIfNeeded", {"backendNodeId": bid},
                     session_id=frame.session_id)
    except Exception:
        pass
    child = frame
    while child.parent is not None:
        parent = child.parent
        if child.owner_bid:
            try:
                parent.c.call("DOM.scrollIntoViewIfNeeded",
                              {"backendNodeId": child.owner_bid},
                              session_id=parent.session_id)
            except Exception:
                pass
        child = parent


def _quad(frame, bid, clip=True):
    """Centre (x, y) of the first non-empty content quad in main-viewport CSS px, clipped
    to the visible part of the frame (and its ancestors) when `clip` is true, or None."""
    frame.enable("DOM")
    quads = frame.c.call("DOM.getContentQuads", {"backendNodeId": bid},
                         session_id=frame.session_id).get("quads", [])
    root = frame.session_root           # quads are in its viewport
    ox, oy, sx, sy = root._view()[:4] if root.parent is not None else (0, 0, 1, 1)
    rect = frame.visible_clip_main() if clip else None
    if clip and rect is None:
        return None
    for q in quads:
        xs = [ox + v * sx for v in q[0::2]]
        ys = [oy + v * sy for v in q[1::2]]
        area = abs(sum(xs[i] * ys[(i + 1) % 4] - xs[(i + 1) % 4] * ys[i] for i in range(4))) / 2
        if area <= 0.5:
            continue
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        if rect is not None:
            x0, x1 = max(x0, rect[0]), min(x1, rect[2])
            y0, y1 = max(y0, rect[1]), min(y1, rect[3])
            if x1 - x0 < 1 or y1 - y0 < 1:
                continue
        return ((x0 + x1) / 2, (y0 + y1) / 2)
    return None


def _hit_point(frame, bid, pt, press=False):
    """Is the main-viewport point over the target element, inside its frame and with no
    ancestor overlay covering the iframe? True, or the cover descriptor as a string.
    `press`: a control in a table row covers the row."""
    clip = frame.visible_clip_main()
    if clip is None or not (clip[0] <= pt[0] <= clip[2] and clip[1] <= pt[1] <= clip[3]):
        return "outside the frame"
    try:
        hit = frame.call_on(bid, JS_HIT, *frame.to_local(*pt), sorted(CONTROLS) if press else None)
    except Exception:
        return "nothing"
    if not hit or not hit.get("ok"):
        return (hit or {}).get("cover") or "nothing"
    child, anc = frame, frame.parent
    while anc is not None:
        try:
            hit = anc.call_on(child.owner_bid, JS_HIT, *anc.to_local(*pt))
        except Exception:
            return "nothing"
        if not hit or not hit.get("ok"):
            return (hit or {}).get("cover") or "nothing"
        child, anc = anc, anc.parent
    return True


def _actionable(pg, loc, deadline, *, enabled=True, hit_test=True, editable=False,
                press=False):
    """Poll until the element is attached, visible, enabled, stable, scrolled in and
    on top at its centre. Returns (backend_id, (x, y), state). Raises DomError.
    `press`: the point will be pressed, so on a table row it must not belong to a control."""
    pg.enable("DOM")
    why = "not found"
    last = None
    while True:
        try:
            bid = loc.find()
            frame = loc.page or pg
            frame.enable("DOM")
            if bid is None:
                why = "not found"
            else:
                st = frame.call_on(bid, JS_STATE)
                if not st or not st.get("connected"):
                    why = "detached"
                elif not st["visible"]:
                    why = "not visible"
                elif enabled and not st["enabled"]:
                    why = "disabled"
                elif editable and not st["editable"]:
                    raise DomError(f"{loc.desc} is not editable (<{st['tag']}>)", "bad-args")
                else:
                    _scroll_chain_into(frame, bid)
                    pts = _row_points(pg, frame, bid, press)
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
                                hit = _hit_point(frame, bid, pt, press)
                                if hit is True:
                                    chosen = pt
                                    break
                                cover = hit if isinstance(hit, str) else "nothing"
                            if chosen is not None:
                                return bid, chosen, st
                            # it stood still; keep `last` so the next poll re-tests the hit
                            # instead of reporting a phantom "moving"
                            why = f"obscured by <{cover or 'nothing'}>"
        except JSError:
            raise
        except NoFrame as e:
            why, last = str(e), None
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


def _row_points(pg, frame, bid, press=False):
    """Candidate click points in main-viewport CSS px, best first: a treeitem/menuitem's
    own row label, the free places of a table row, else the element's visible centre."""
    try:
        pts = frame.call_on(bid, JS_ROW_POINTS, sorted(CONTROLS), press)
    except JSError:
        pts = None
    if pts == "controls":
        raise DomError("every part of this row holds a control; aim at one of them", "bad-args")
    only = isinstance(pts, dict)        # a row to press: never fall back to its centre
    if only:
        pts = pts["only"]
    if pts:
        clip = frame.visible_clip_main()
        out = []
        for p in pts:
            if not (isinstance(p, list) and len(p) == 2):
                continue
            x, y = frame.to_main(float(p[0]), float(p[1]))
            if clip is not None and not (clip[0] <= x <= clip[2] and clip[1] <= y <= clip[3]):
                continue
            out.append((x, y))
        if out:
            return out
    if only:
        return []
    pt = _quad(frame, bid)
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


def _delivered(what):
    return DomError(f"the {what} was sent, but the page has not answered yet: it may still be "
                    f"working on it; check the page before you repeat it", "timeout", delivered=True)


def _press_release(pg, x, y, *, button="left", count=1, modifiers=0):
    bits = MOUSE_BUTTON_BITS[button]
    kw = {"button": button, "modifiers": modifiers, "clickCount": count}
    released = {"type": "mouseReleased", "x": x, "y": y, "buttons": 0, **kw}
    pressed = False
    try:
        _mouse(pg, "mousePressed", x, y, buttons=bits, **kw)
        pressed = True
        pg.c.call("Input.dispatchMouseEvent", released)
    except CDPTimeout:
        # The browser answers when the page has handled the event. It has the press, so the
        # click happens, only later: failing as if it had not invites a second one.
        if not pressed:                 # do not leave the button down
            pg.c.notify("Input.dispatchMouseEvent", released)
        raise _delivered("click") from None


def _guards(frame, bid):
    out = [(frame, bid)]
    child = frame
    while child.parent is not None:
        out.append((child.parent, child.owner_bid))
        child = child.parent
    return out


def _end_guards(guards):
    hits = []
    for gpg, _gbid in guards:
        try:
            h = gpg.eval(JS_GUARD_END)
        except Exception:
            h = None
        if h:
            hits.append(h)
    return hits


def _press_on(pg, loc, timeout_ms, press, modifiers=0):
    """Aim at the element and call press(x, y), again if something got in its way."""
    deadline = time.time() + timeout_ms / 1000
    while True:
        bid, (x, y), _ = _actionable(pg, loc, deadline, press=True)
        frame = loc.page or pg
        _mouse(pg, "mouseMoved", x, y, modifiers=modifiers)
        guards = _guards(frame, bid)
        installed = []
        ok = True
        for gpg, gbid in guards:
            try:
                gpg.call_on(gbid, JS_GUARD, sorted(CONTROLS))
                installed.append((gpg, gbid))
            except Exception:               # replaced as the mouse arrived: aim again
                ok = False
                break
        if not ok:
            _end_guards(installed)
            if time.time() >= deadline:
                raise DomError("detached")
            continue
        try:
            press(x, y)
        finally:
            hits = _end_guards(installed)
        hit = next((h for h in hits if not h.get("ok")), None)
        if hit is None:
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
    main = pg.main_pg or pg
    try:
        frames = main.frames(ttl=0.2)
    except Exception:
        frames = [main]
    frame = main
    while True:
        lx, ly = frame.to_local(x, y)
        info = frame.eval(f"__cx.hitAt({lx!r}, {ly!r})")
        child = None
        if info and info.get("tag") in ("iframe", "frame"):
            for f in frames:
                if f.parent is frame:
                    try:
                        hit = f.parent.call_on(f.owner_bid, JS_HIT, lx, ly)
                    except Exception:
                        hit = None
                    if hit and hit.get("ok"):
                        child = f
                        break
        if child is None:
            if info is not None and frame.parent is not None:
                info = dict(info)
                info["frame"] = frame.display_url()
            return info
        frame = child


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
        frame = loc.page or pg
        frame.enable("DOM")
        x, y = frame.to_local(*pt)
        remote = frame.eval(f"__cx.scrollAt({x!r}, {y!r})", by_value=False)
        bid = frame.backend_of(remote) or _root_scroller_bid(frame)
        point = pt
    else:
        frame = pg
        bid = _root_scroller_bid(pg)
        vw, vh = _viewport(pg)
        if not vw or not vh:
            raise DomError("could not read the viewport size", "bad-args")
        point = (vw / 2, vh / 2)
    desc = frame.call_on(bid, JS_DESC) or "page"
    info = frame.call_on(bid, JS_SCROLL_INFO) or {}
    return point, bid, info, desc, frame


def _wheel(pg, x, y, dx=0, dy=0, modifiers=0):
    _mouse(pg, "mouseWheel", x, y, deltaX=dx, deltaY=dy, modifiers=modifiers)


def _settle(frame, bid, quiet=0.05, timeout=2.0, target=None):
    end = time.time() + max(0.05, timeout)
    last, since = None, time.time()
    info = {}
    while True:
        try:
            info = frame.call_on(bid, JS_SCROLL_INFO) or {}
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


def _at_end(info, axis):
    return info.get("max" + axis.upper(), 0) <= info.get(axis, 0) + 1


def _scroll_result(desc, before, after, extra=None, sideways=False):
    """`atEnd` is about the way the command goes: down, or to the right when it moves only
    `sideways` or the scroller has no other way."""
    axis = "x" if sideways or after.get("maxY", 0) < 1 <= after.get("maxX", 0) else "y"
    out = {
        "element": desc,
        "scrolled": {"x": round(after.get("x", 0) - before.get("x", 0), 3),
                     "y": round(after.get("y", 0) - before.get("y", 0), 3)},
        "position": {"x": round(after.get("x", 0), 3), "y": round(after.get("y", 0), 3)},
        "atEnd": _at_end(after, axis),
    }
    if extra:
        out.update(extra)
    return out


def scroll_default(pg, loc, timeout_ms):
    deadline = time.time() + timeout_ms / 1000
    point, bid, before, desc, frame = _prepare_scroll(pg, loc, deadline)
    if before.get("maxY", 0) > before.get("y", 0) + 0.5:
        dx, dy = 0, before.get("ch") or 0
    elif before.get("maxX", 0) > before.get("x", 0) + 0.5:
        dx, dy = before.get("cw") or 0, 0
    else:
        dx, dy = 0, before.get("ch") or 0
    _wheel(pg, point[0], point[1], dx=dx, dy=dy)
    after = _settle(frame, bid, quiet=0.04,
                    timeout=max(0.2, min(1.5, deadline - time.time())))
    return _scroll_result(desc, before, after, sideways=bool(dx and not dy))


def scroll_by(pg, loc, dx, dy, timeout_ms):
    deadline = time.time() + timeout_ms / 1000
    point, bid, before, desc, frame = _prepare_scroll(pg, loc, deadline)
    _wheel(pg, point[0], point[1], dx=dx, dy=dy)
    after = _settle(frame, bid, quiet=0.04,
                    timeout=max(0.2, min(1.5, deadline - time.time())))
    return _scroll_result(desc, before, after, sideways=bool(dx and not dy))


def scroll_to(pg, loc, where, timeout_ms):
    deadline = time.time() + timeout_ms / 1000
    point, bid, before, desc, frame = _prepare_scroll(pg, loc, deadline)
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
        frame.call_on(bid, JS_SCROLL_TO, x, y)
    target = (before.get("x", 0) if x is None else x,
              before.get("y", 0) if y is None else y)
    after = _settle(frame, bid, quiet=0.15, timeout=max(0.3, min(4.0, deadline - time.time())),
                    target=target)
    return _scroll_result(desc, before, after)


def scroll_into(pg, loc, timeout_ms):
    deadline = time.time() + timeout_ms / 1000
    pg.enable("DOM")
    while True:
        bid, frame, why = None, pg, "not found"
        try:
            bid = loc.find()
            frame = loc.page or pg
            frame.enable("DOM")
            if bid is not None:
                st = frame.call_on(bid, JS_STATE)
                if st and st.get("connected") and st.get("visible"):
                    break
                why = "not visible" if st and st.get("connected") else "not found"
        except NoFrame as e:
            why = str(e)
        except DomError:
            raise
        except Exception:
            why = "unstable"
        bid = None
        if time.time() >= deadline:
            raise DomError(why)
        time.sleep(POLL)
    remote = frame.call_on_remote(bid, JS_SCROLL_PARENT)
    scroller = frame.backend_of(remote) or _root_scroller_bid(frame)
    desc = frame.call_on(scroller, JS_DESC) or "page"
    before = frame.call_on(scroller, JS_SCROLL_INFO) or {}
    _scroll_chain_into(frame, bid)
    after = _settle(frame, scroller, quiet=0.2,
                    timeout=max(0.3, min(4.0, deadline - time.time())))
    if desc != "page":
        root = _root_scroller_bid(frame)
        if root != scroller:
            _settle(frame, root, quiet=0.2,
                    timeout=max(0.2, min(2.0, deadline - time.time())))
            after = frame.call_on(scroller, JS_SCROLL_INFO) or after
    return _scroll_result(desc, before, after,
                          {"into": loc.desc, "matched": loc.matches, "hit": loc.hit})


def scroll_until_text(pg, loc, text, timeout_ms):
    import json as _j
    deadline = time.time() + timeout_ms / 1000
    point, bid, before, desc, frame = _prepare_scroll(pg, loc, deadline)
    expr = f"__cx.textInView({_j.dumps(text)})"
    while True:
        try:
            if frame.eval(expr):
                after = frame.call_on(bid, JS_SCROLL_INFO) or before
                return _scroll_result(desc, before, after,
                                      {"found": True, "untilText": text})
        except DomError:
            raise
        except Exception:
            pass
        if time.time() >= deadline:
            raise DomError(f"timeout: text {text!r} was not found after scrolling", "timeout")
        info = frame.call_on(bid, JS_SCROLL_INFO) or before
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
                    if frame.eval(expr):
                        after = frame.call_on(bid, JS_SCROLL_INFO) or info
                        return _scroll_result(desc, before, after,
                                              {"found": True, "untilText": text})
                except DomError:
                    raise
                except Exception:
                    pass
                info2 = frame.call_on(bid, JS_SCROLL_INFO) or info
                if (info2.get("maxY"), info2.get("maxX")) != (maxy, maxx):
                    info = info2
                    moved = True
                    break
            if not moved:
                raise DomError(f"text {text!r} was not found (reached the end)", "not-found")
            continue
        _wheel(pg, point[0], point[1], dx=dx, dy=dy)
        _settle(frame, bid, quiet=0.03,
                timeout=min(0.5, max(0.1, deadline - time.time())))


# --------------------------------------------------------------------------
# dragging
# --------------------------------------------------------------------------
def _point_valid(pg, frame, bid, pt):
    try:
        return _hit_point(frame, bid, pt) is True
    except Exception:
        return False


def _resolve_drag(pg, src_loc, src_at, dst_loc, dst_at, dst_by, deadline):
    src_hit, src_bid, src_frame = None, None, pg
    if src_at is not None:
        _check_point(pg, src_at[0], src_at[1])
        src_pt = src_at
        src_hit = hit_at(pg, src_at[0], src_at[1])
    else:
        src_bid, src_pt, _ = _actionable(pg, src_loc, deadline, enabled=False)
        src_frame = src_loc.page or pg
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
        if src_bid is not None and not _point_valid(pg, src_frame, src_bid, src_pt):
            src_bid, src_pt, _ = _actionable(pg, src_loc, deadline, enabled=False)
        elif src_bid is None and hit_at(pg, src_pt[0], src_pt[1]) != src_hit:
            raise DomError("the source point no longer hits the same element; "
                           "use a locator source or scroll so both fit", "bad-args")
        return src_pt, dst_at
    dst_bid, dst_pt, _ = _actionable(pg, dst_loc, deadline, enabled=False)
    dst_frame = dst_loc.page or pg
    if src_bid is not None:
        if not _point_valid(pg, src_frame, src_bid, src_pt):
            try:
                src_bid, src_pt, _ = _actionable(pg, src_loc, deadline, enabled=False)
                src_frame = src_loc.page or pg
            except DomError:
                raise DomError(
                    f"source {src_loc.desc} and target {dst_loc.desc} are not both visible "
                    f"in the viewport; scroll so both fit, or use --to/--by", "bad-args") from None
            if not _point_valid(pg, dst_frame, dst_bid, dst_pt):
                raise DomError(
                    f"source {src_loc.desc} and target {dst_loc.desc} are not both visible "
                    f"in the viewport; scroll so both fit, or use --to/--by", "bad-args")
    elif hit_at(pg, src_pt[0], src_pt[1]) != src_hit:
        raise DomError(
            f"scrolling {dst_loc.desc} into view moved the page under the source point; "
            f"use a locator source or scroll so both fit", "bad-args")
    return src_pt, dst_pt


def _drain_drag_intercepted(pg, wait_s):
    c = pg.c
    def scan(m):
        if isinstance(m, dict) and m.get("method") == "Input.dragIntercepted":
            return (m.get("params") or {}).get("data")
        return None
    for m in list(c.buf):
        d = scan(m)
        if d is not None:
            c.buf.remove(m)
            return d
    end = time.time() + wait_s
    while time.time() < end:
        try:
            m = c.q.get(timeout=max(0.0, min(0.03, end - time.time())))
        except Exception:
            break
        if "__error__" in m:
            raise ConnectionError(m["__error__"])
        d = scan(m)
        if d is not None:
            return d
        c.buf.append(m)
    return None


def _drag_dispatch(pg, src_pt, dst_pt, steps, modifiers=0):
    sx, sy = src_pt
    tx, ty = dst_pt
    steps = max(1, int(steps))
    pts = [(sx + (tx - sx) * i / steps, sy + (ty - sy) * i / steps)
           for i in range(1, steps + 1)]
    down, sent, last, native = False, False, (sx, sy), False
    try:
        pg.c.call("Input.setInterceptDrags", {"enabled": True})
        _mouse(pg, "mouseMoved", sx, sy, modifiers=modifiers)
        down = sent = True
        _mouse(pg, "mousePressed", sx, sy, button="left", buttons=1, clickCount=1,
               modifiers=modifiers)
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
            down = False
            _mouse(pg, "mouseReleased", tx, ty, button="left", buttons=0, clickCount=1,
                   modifiers=modifiers)
        return native
    except CDPTimeout:
        if not sent:
            raise
        raise _delivered("drag") from None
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


def focused_page(pg):
    """The frame that has the focus. Every frame keeps an active element of its own, so
    follow the chain down from the main one: while it is an iframe, go into that frame."""
    frame, frames = pg.main_pg or pg, None
    while True:
        remote = frame.eval("(function() {" + JS_INPUT_HELPERS +
                            " const a = cxDeepActive(document);"
                            " return a && /^i?frame$/i.test(a.tagName) ? a : null; })()", by_value=False)
        bid = frame.backend_of(remote)
        if bid is None:
            return frame
        frames = frames or frame.main_pg.frames()
        inner = next((f for f in frames if f.parent is frame and f.owner_bid == bid), None)
        if inner is None:
            return frame
        frame = inner


def focus_selector(pg, selector, frame=None):
    """Focus the (visible) element a CSS selector names, also across frames and open
    shadow roots. Returns {notFound, target, took, active, editable}; raises NotFound
    when absent. The chosen frame Page is in `_page`."""
    loc = by_selector(pg, selector, frame=frame)
    bid = loc.find()
    if bid is None:
        raise NotFound(f"selector not found: {selector}")
    fpg = loc.page or pg
    try:
        info = fpg.call_on(bid, JS_FOCUS_TARGET)
    except Exception:
        raise NotFound(f"selector not found: {selector}") from None
    if not info or info.get("notFound"):
        raise NotFound(f"selector not found: {selector}")
    info["_page"] = fpg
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
    fpg = loc.page or pg
    fpg.enable("DOM")
    tag, typ = st["tag"], st["type"]
    if tag == "input" and typ in NON_TEXT_INPUT_TYPES:
        raise DomError(f"cannot fill an <input type={typ}> ({loc.desc})", "bad-args")
    try:
        fpg.c.call("DOM.focus", {"backendNodeId": bid}, session_id=fpg.session_id)
    except Exception:
        pass
    fs = _focus_state(fpg, bid)
    if not fs or not fs.get("took"):
        raise _focus_failed(loc, fs, value)
    loc.pin(bid, fpg)
    if tag == "select":
        chosen = fpg.call_on(bid, JS_SELECT_OPTION, value)
        if chosen is None:
            raise DomError(f"no option {value!r} in {loc.desc}", "not-found")
        return _read_back(fpg, loc, chosen)
    if tag == "input" and typ in SPECIAL_INPUT_TYPES:
        fpg.call_on(bid, JS_SET_NATIVE, value)
        return _read_back(fpg, loc, value)
    fpg.call_on(bid, JS_SELECT_ALL)
    if tag == "textarea" and (fpg.call_on(bid, JS_READ_VALUE) or {}).get("hidden_editor"):
        # Monaco keeps the document outside its hidden textarea: a DOM selection only covers
        # the part in it. Not for other fields, where the page may use the shortcut itself.
        key(pg, "Mod+A", frame=fpg)
    if value:
        pg.c.call("Input.insertText", {"text": value})
    else:
        key(pg, "Delete", frame=fpg)
    try:
        fpg.call_on(bid, JS_CHANGE)
    except Exception:
        pass
    return _read_back(fpg, loc, value)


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


def key(pg, spec, frame=None):
    """Press one key or chord (`Shift+Tab`, `Mod+K`, `Ctrl+Shift+P`, `F2`, `+`, ...).
    Raises DomError(`bad-args`) for an unknown name, listing the valid ones.
    Key events for a cross-origin frame go on that frame's session."""
    session = frame.session_id if frame is not None else None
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
    pg.c.call("Input.dispatchKeyEvent", down, session_id=session)
    up = {"type": "keyUp", "key": key_name, "code": code,
          "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": bits}
    pg.c.call("Input.dispatchKeyEvent", up, session_id=session)


def press_enter(pg, loc, timeout_ms=5000):
    bid, _, _ = _actionable(pg, loc, time.time() + timeout_ms / 1000, enabled=False, hit_test=False)
    fpg = loc.page or pg
    fpg.enable("DOM")
    fpg.c.call("DOM.focus", {"backendNodeId": bid}, session_id=fpg.session_id)
    key(pg, "Enter", frame=fpg)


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


def _wait_frames(pg, expr, gone, timeout_ms, what, frame_sub):
    """Until any visible frame says yes to `expr`; for `gone`, until all of them say no."""
    state = {"quiet": 0, "seen": False, "why": None}

    def pred():
        state["why"] = None
        try:
            frames = pg.visible_frames(frame_sub=frame_sub)
            state["seen"] = True
        except NoFrame as e:
            # Not there: a typo, or not yet, unless this wait has seen it before.
            if not gone or not (state["seen"] or e.hidden):
                state["why"] = str(e)
                return False
            frames = []
        if not gone:
            return any(r for _, _, r in _ask_frames(frames, lambda f: f.eval(expr)))
        # A frame that cannot be asked may still show it, and one that is reloading shows
        # nothing for a moment: with frames, "gone" has to hold twice.
        silent = pg.silent_frames(frame_sub)
        if silent:
            state["why"] = "a frame does not answer: " + ", ".join(silent[:3])
        if silent or any([f.eval(expr) for f in frames]):
            state["quiet"] = 0
            return False
        state["quiet"] += 1
        return state["quiet"] >= (2 if len(frames) != 1 or frame_sub else 1)
    try:
        _poll(pred, timeout_ms, what)
    except JSError:
        raise
    except DomError as e:
        if state["why"]:
            raise DomError(f"{e}: {state['why']}", e.kind) from None
        raise


def wait_selector(pg, sel, gone, timeout_ms, frame=None):
    import json as _j
    expr = f"__cx.anyVisibleSelector({_j.dumps(sel)})"
    _wait_frames(pg, expr, gone, timeout_ms, f"selector {sel!r}" + (" gone" if gone else ""), frame)


def wait_text(pg, text, gone, timeout_ms, frame=None):
    import json as _j
    expr = f"__cx.anyVisibleText({_j.dumps(text)})"
    _wait_frames(pg, expr, gone, timeout_ms, f"text {text!r}" + (" gone" if gone else ""), frame)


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
# Roles that are one thing to press. A grid cell is a place, not a control: it often takes the
# focus itself and has things of its own inside.
CONTROLS = INTERACTIVE - {"gridcell", "columnheader"}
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
    """Non-ignored AX nodes of one frame.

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
                          {"backendNodeId": backend_id, "fetchRelatives": False},
                          session_id=pg.session_id).get("nodes", [])
    except (ConnectionError, TimeoutError):
        raise
    except Exception:
        return True                     # the node is gone
    return bool(nodes and nodes[0].get("ignored"))


def _ax_fetch(pg):
    pg.ensure_frame_id()
    pg.enable("Accessibility")
    return list(pg.c.call("Accessibility.getFullAXTree", {"frameId": pg.frame_id},
                          session_id=pg.session_id, timeout=60).get("nodes", []))


def _dom_snapshot(pg):
    """One DOMSnapshot call for this frame's session → per-backend-id layout info."""
    r = pg.c.call("DOMSnapshot.captureSnapshot",
                  {"computedStyles": ["cursor", "visibility", "display"]},
                  session_id=pg.session_id, timeout=60)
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
        fid = d.get("frameId")
        fid = S(fid) if isinstance(fid, int) else (fid or "")
        docs.append({
            "i": di, "count": count, "parent": n["parentIndex"], "type": n["nodeType"],
            "name": [S(x) for x in n["nodeName"]], "value": n.get("nodeValue", []),
            "backend": n["backendNodeId"], "attrs": attrs, "clickable": clickable,
            "box": box, "cursor": cursor, "vis": vis, "S": S,
            "framed": set(n.get("contentDocumentIndex", {}).get("index", [])),
            "scroll": (d.get("scrollOffsetX", 0), d.get("scrollOffsetY", 0)),
            "frame": fid,
        })
    return docs


def _session_docs(pg, cache):
    key = pg.session_id
    if key not in cache:
        cache[key] = _dom_snapshot(pg)
    return cache[key]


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
        root = pg.c.call("DOM.getDocument", {"depth": -1, "pierce": True},
                         session_id=pg.session_id, timeout=60)["root"]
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
                walk_elem(n, tag, f":nth-of-type({seen[tag]})" if total[tag] > 1 else "",
                          parent_chain)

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
                         if c.get("nodeType") == 1 and (c.get("nodeName") or "").lower() == "html"),
                        None)
            body = None
            if html:
                body = next((c for c in html.get("children", [])
                             if c.get("nodeType") == 1
                             and (c.get("nodeName") or "").lower() == "body"), None)
            if body is not None:
                walk_elem(body, "body", "", [])
                return
        walk_all(elem_children(container), [])

    walk_root(root, "", True)
    return out


CANVAS_MIN_AREA = 100_000               # CSS px²; a sparkline or an icon is not worth a warning


def _virtual_grids(pg, docs, sel_map):
    """`[{kind, rows, approxTotal, selector}]`: grids with more rows than the page holds.
    `selector` names one of the rows, to scroll the grid by."""
    out = []
    try:
        for k, grid in enumerate(pg.eval("__cx.virtualGrids()") or []):
            row = pg.backend_of(pg.eval(f"__cx.lastGrids[{k}]", by_value=False))
            sel = sel_map.get(row) or next((_css_path(d, d["backend"].index(row)) for d in docs
                                            if row in d["backend"]), None)
            if sel:
                out.append({"kind": "virtual-grid", **grid, "selector": sel})
    except (ConnectionError, TimeoutError):
        raise
    except Exception:
        pass                            # the page changed under us
    return out


def _unreadable(pg, docs, included, sel_map):
    """What a frame shows that a snapshot cannot list: `[{kind, width, height, …}]`, and the
    grids of _virtual_grids.

    A canvas is pixels. An iframe is here when its frame is not in `included`: it could not
    be attached or read. Its `frameId` is also its id in `list`."""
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
            elif b[2] >= FRAME_MIN[0] and b[3] >= FRAME_MIN[1]:
                try:
                    node = pg.c.call("DOM.describeNode", {"backendNodeId": d["backend"][i]},
                                     session_id=pg.session_id)["node"]
                except (ConnectionError, TimeoutError):
                    raise
                except Exception:
                    continue            # removed since the DOM snapshot
                if node.get("frameId") not in included:
                    out.append({"kind": "frame", **size, "frameId": node.get("frameId"),
                                "url": d["attrs"][i].get("src", "")})
    return out + _virtual_grids(pg, docs, sel_map)


# For each selector the points of the element where it is on top: none when something else lies
# over all of it. null: nothing to say (scrolled out of its box, takes no clicks, not found).
JS_ON_TOP = "(sels, clip, all) => {" + JS_HIT_OF + JS_CLIP + r"""
  const up = n => n.assignedSlot || n.parentNode || n.host;
  // The selectors are paths as _selector_map makes them. Walk them with a memory: asking the
  // browser for the 5000th `button:nth-of-type(n)` in a list takes seconds.
  const found = new Map(), byTag = new Map();
  const kid = (parent, step) => {
    const [, tag, nth] = step.match(/^(.+?)(?::nth-of-type\((\d+)\))?$/);
    if (!byTag.has(parent)) {
      const tags = {};
      for (const c of parent.children) (tags[c.localName.toLowerCase()] ||= []).push(c);
      byTag.set(parent, tags);
    }
    return (byTag.get(parent)[tag] || [])[(nth || 1) - 1] || null;
  };
  const find = path => {
    if (found.has(path)) return found.get(path);
    const shadow = path.lastIndexOf(' >>> '), child = path.lastIndexOf(' > ');
    const at = Math.max(shadow, child), step = at < 0 ? path : path.slice(at + (at === shadow ? 5 : 3));
    let root = at < 0 ? document : find(path.slice(0, at)), el = null;
    if (root && at >= 0 && at === shadow) root = root.shadowRoot;
    if (root && step[0] === '#') {
      const got = root.querySelectorAll(step);
      el = got.length === 1 ? got[0] : null;
    } else if (root) el = root === document ? document.body : kid(root, step);
    found.set(path, el);
    return el;
  };
  const topAt = (x, y) => {
    let el = document.elementFromPoint(x, y);
    while (el && el.shadowRoot) {
      const inner = el.shadowRoot.elementFromPoint(x, y);
      if (!inner || inner === el) break;
      el = inner;
    }
    return el;
  };
  const inside = (el, t) => { for (let n = el; n; n = up(n)) if (n === t) return true; return false; };
  return sels.map(sel => {
    const t = find(sel);
    if (!t || getComputedStyle(t).pointerEvents === 'none') return null;
    const r = t.getBoundingClientRect(), box = cxClip(t, clip);
    const x0 = Math.max(r.left, box[0]), y0 = Math.max(r.top, box[1]);
    const w = Math.min(r.right, box[2]) - x0, h = Math.min(r.bottom, box[3]) - y0;
    if (w < 1 || h < 1) return box.folded ? [] : null;
    const out = [];
    for (const [fx, fy] of [[.5, .5], [.1, .1], [.9, .1], [.1, .9], [.9, .9]]) {
      const x = x0 + w * fx, y = y0 + h * fy, el = topAt(x, y);
      // its own ancestor there: a gap in the element, not a layer over it
      if (!el || cxHitOf(el, t).ok || inside(t, el)) { out.push([x, y]); if (!all) break; }
    }
    return out;
  });
}"""

# Which of the points in this iframe are not under a layer of the page around it?
JS_FRAME_ON_TOP = "function(pts) { const hit = " + JS_HIT + ";" + JS_CLIP + r"""
  const c = cxClip(this, [-Infinity, -Infinity, Infinity, Infinity]);
  return pts.map(([x, y]) => x < c[0] || y < c[1] || x > c[2] || y > c[3] || hit.call(this, x, y).ok);
}"""


def _mark_covered(frame, entries):
    """Set `covered` on the entries in view that lie under something else, in their frame or
    in one around it. One call per frame, however many entries there are."""
    import json as _j
    entries = [e for e in entries if e["inViewport"]]
    try:
        clip = frame.visible_clip_main()
        if not entries or clip is None:
            return
        local = [*frame.to_local(clip[0], clip[1]), *frame.to_local(clip[2], clip[3])]
        tops = frame.eval(f"({JS_ON_TOP})({_j.dumps([e['selector'] for e in entries])}, {local}, "
                          f"{'true' if frame.parent is not None else 'false'})")
        known = [(e, pts) for e, pts in zip(entries, tops) if pts is not None]
        child = frame
        while child.parent is not None:
            anc = child.parent
            view, up = frame._view()[:4], anc._view()[:4]
            flat = [[(view[0] + x * view[2] - up[0]) / up[2], (view[1] + y * view[3] - up[1]) / up[3]]
                    for _, pts in known for x, y in pts]
            hits = iter(anc.call_on(child.owner_bid, JS_FRAME_ON_TOP, flat) if flat else [])
            known = [(e, [p for p in pts if next(hits)]) for e, pts in known]
            child = anc
    except (ConnectionError, TimeoutError):
        raise
    except Exception:
        return                          # the page changed under us: say nothing
    for e, pts in known:
        if not pts:
            e["covered"] = True


def snapshot(pg, max_n=200, frame_sub=None):
    """(elements, total, unreadable). Elements: from the AX tree, plus pointer/click-listener
    elements with no interactive role, in document order (main frame first, then each
    descendant frame), at most `max_n` of `total`. Entries of a frame carry `frame` (its
    URL) and `frameId`. For `unreadable` see _unreadable and the frame warnings."""
    main = pg.main_pg or pg
    frames = main.visible_frames(frame_sub=frame_sub)
    settle_until = time.time() + 3.0    # shared: a page full of ads must not wait for each
    doc_cache, read = {}, []
    nth_count = {}
    picked = []
    sel_maps = {}
    for frame in frames:
        try:
            docs = _session_docs(frame, doc_cache)
            doc = next((d for d in docs if d["frame"] == frame.frame_id), None)
            if doc is None and frame.session_root is frame and docs:
                doc = docs[0]
            if doc is None:
                continue
            ax = _ax_nodes(frame, _must_cover([doc]), max(0.3, settle_until - time.time()))
        except Exception:
            if frame.parent is None:
                raise
            continue                    # gone meanwhile, or named below as not included
        read.append((frame, doc))
        if frame.session_id not in sel_maps:
            sel_maps[frame.session_id] = _selector_map(frame)
        sel_map = sel_maps[frame.session_id]
        by_backend = {}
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
        children = {}
        for i, p in enumerate(doc["parent"]):
            children.setdefault(p, []).append(i)
        doc["children"] = children
        try:
            ox, oy, kx, ky = frame._view()[:4]
            clip = frame.visible_clip_main()
        except (ConnectionError, TimeoutError):
            raise
        except Exception:
            ox = oy = 0.0
            kx = ky = 1.0
            clip = None
        frame_url = frame.display_url() if frame.parent is not None else None
        first = len(picked)
        cand = {}
        for i in range(doc["count"]):
            if doc["type"][i] != 1 or i not in doc["box"]:
                continue
            b = doc["box"][i]
            if b[2] <= 0 or b[3] <= 0 or doc["vis"].get(i) == "hidden":
                continue
            info = by_backend.get(doc["backend"][i])
            target = info and info["role"] not in NOT_TARGETS and (
                info["role"] in INTERACTIVE or info["props"].get("focusable"))
            # a row that only takes the focus has no name in the tree: go by its text, as for others
            focus_row = target and info["role"] not in INTERACTIVE and _is_row(doc, i)
            if target and not focus_row:
                cand[i] = "ax"
                continue
            nm = doc["name"][i]
            if nm in ("HTML", "BODY"):
                continue
            p = doc["parent"][i]
            pointer = doc["cursor"].get(i) == "pointer" and doc["cursor"].get(p) != "pointer"
            if pointer or focus_row or i in doc["clickable"]:
                cand[i] = "click-pointer" if pointer else "click"
        has_desc, in_ax = set(), set()
        for i in cand:
            p = doc["parent"][i]
            while p is not None and p >= 0:
                has_desc.add(p)
                # only a control: a container that merely takes the focus says nothing about
                # what is inside it
                if cand.get(p) == "ax" and by_backend[doc["backend"][p]]["role"] in CONTROLS:
                    in_ax.add(i)
                p = doc["parent"][p]
        # a clickable row is one entry, whatever is in it; its cells are told in `cells`
        cells_of = {i: _row_cells(doc, i) for i, src in cand.items() if src != "ax" and _is_row(doc, i)}
        in_row = {c for cells in cells_of.values() for c in cells}
        sx, sy = doc["scroll"]
        for i, src in cand.items():
            if src != "ax" and (i in in_ax or i in in_row or (i in has_desc and i not in cells_of)):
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
            fx, fy = ox + (b[0] - sx) * kx, oy + (b[1] - sy) * ky
            in_vp = bool(clip and fx + b[2] * kx > clip[0] and fx < clip[2]
                         and fy + b[3] * ky > clip[1] and fy < clip[3])
            in_main = _under(doc, i, lambda j: doc["name"][j] == "MAIN"
                             or doc["attrs"][j].get("role") == "main")
            entry = {"role": role, "name": (name or "")[:70], "value": value, "states": states,
                     "backendNodeId": bid,
                     "selector": sel_map.get(bid) or _css_path(doc, i),
                     "inViewport": in_vp, "nth": nth, "_main": in_main}
            if tag is not None:
                entry["tag"] = tag
            if click_text is not None:
                entry["text"] = click_text
            if i in cells_of:
                kids = [j for j in children.get(i, []) if doc["type"][j] == 1]
                entry["cells"] = [_node_text(doc, c) for c in cells_of[i] or kids]
            if name and len(name) > 70:
                entry["nameFull"] = name
            if frame.parent is not None:
                entry["frame"] = frame_url
                entry["frameId"] = frame.frame_id
            picked.append(entry)
        _mark_covered(frame, picked[first:])
    counts = {}
    for e in picked:
        key = ((CLICKABLE, e.get("tag"), e.get("text")) if e["role"] == CLICKABLE
               else (e["role"], e.get("nameFull") or e["name"]))
        counts[key] = counts.get(key, 0) + 1
    for e in picked:
        key = ((CLICKABLE, e.get("tag"), e.get("text")) if e["role"] == CLICKABLE
               else (e["role"], e.get("nameFull") or e["name"]))
        e["unique"] = counts[key] == 1
    els = picked
    total = len(els)
    if max_n and total > max_n:
        rank = lambda e: 3 if e.get("covered") else 0 if e["inViewport"] else (1 if e["_main"] else 2)
        keep = sorted(range(len(els)), key=lambda k: (rank(els[k]), k))[:max_n]
        els = [els[k] for k in sorted(keep)]
    for k, e in enumerate(els):
        e.pop("_main", None)
        e["ref"] = k
    included = {f.frame_id for f, _ in read}
    return els, total, [u for f, doc in read
                        for u in _unreadable(f, [doc], included, sel_maps[f.session_id])]


def _under(doc, i, pred):
    p = doc["parent"][i]
    while p is not None and p >= 0:
        if pred(p):
            return True
        p = doc["parent"][p]
    return False


NO_TEXT = {"SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE", "HEAD", "TITLE"}
CELL_ROLES = {"cell", "gridcell", "rowheader", "columnheader"}


def _is_row(doc, i):
    return doc["name"][i] == "TR" or doc["attrs"][i].get("role") == "row"


def _row_cells(doc, i):
    """The cells of a row, not those of a table inside it (the same rule as JS_CELL_POINTS)."""
    out, stack = [], list(reversed(doc["children"].get(i, [])))
    while stack:
        j = stack.pop()
        if doc["type"][j] != 1 or _is_row(doc, j):
            continue
        if doc["name"][j] in ("TD", "TH") or doc["attrs"][j].get("role") in CELL_ROLES:
            out.append(j)
        else:
            stack.extend(reversed(doc["children"].get(j, [])))
    return out


def _node_text(doc, i, limit=70):
    """The text of an element, as JS_CLICK_ID reads it: a ref is checked against that."""
    out, size = [], 0
    stack = list(reversed(doc["children"].get(i, [])))
    while stack and size <= limit:      # counted without the spaces an indented page is full of
        j = stack.pop()
        if isinstance(j, str):
            out.append(j)
        elif doc["type"][j] == 3:
            out.append(doc["S"](doc["value"][j]))
            size += len("".join(out[-1].split()))
        elif doc["type"][j] in (1, 11) and doc["name"][j] not in NO_TEXT:
            edge = [" "] if doc["type"][j] == 1 else []
            stack.extend([*edge, *reversed(doc["children"].get(j, [])), *edge])
    return " ".join("".join(out).split())[:limit]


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
                          {"backendNodeId": bid, "fetchRelatives": False},
                          session_id=pg.session_id).get("nodes", [])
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
    `pg` is the frame the entry belongs to. Raises NotFound saying what it is called now."""
    bid0 = entry.get("backendNodeId")
    role = entry.get("role")
    expected_name = _ref_expected_name(entry)
    unique = bool(entry.get("unique"))

    def hit_with_frame(hit):
        if pg.parent is not None and isinstance(hit, dict):
            hit = dict(hit)
            hit["frame"] = pg.display_url()
        return hit

    def find():
        loc.refound = False
        cur = _current_ref_identity(pg, bid0, role) if bid0 else None
        if cur and _same_identity(entry, cur):
            hit = ({"tag": cur.get("tag", ""), "name": cur.get("text", "")}
                   if role == CLICKABLE else {"role": role, "name": cur.get("name", expected_name)})
            return bid0, 1, hit_with_frame(hit), pg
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
                            return bid2, 1, hit_with_frame({"tag": tag, "name": text}), pg
            elif role:
                hits = role_matches(pg, role, expected_name, exact=True)
                if len(hits) == 1:
                    loc.refound = True
                    return hits[0][0], 1, hit_with_frame(
                        {"role": role, "name": _ws(hits[0][1])}), pg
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


def _segment_match(main_pg, seg, scope=None, frame_sub=None):
    """Best AX node for one path segment: an exact (folded) name beats a substring even
    across roles, and with a scope only nodes inside that item's tree branch count."""
    if scope is not None:
        frames = [scope.pg]
    else:
        frames = main_pg.visible_frames(ttl=0.25, frame_sub=frame_sub)
    groups = ({r: [] for r in EXPAND_ROLES}, {r: [] for r in EXPAND_ROLES})
    scope_bid = scope.resolve() if scope is not None else None
    for f in frames:
        for role in EXPAND_ROLES:
            try:
                matches = role_matches(f, role, seg)
            except Exception:
                continue
            for bid, name, props in matches:
                if scope is not None:
                    if scope_bid is None or bid == scope_bid:
                        continue
                    if not _in_scope(f, scope_bid, bid):
                        continue
                if not _has_box(f, bid):
                    continue
                grp = groups[0] if _fold(name) == _fold(seg) else groups[1]
                grp[role].append((bid, name, props, f))
    for src, grp in zip((0, 1), groups):
        for role in EXPAND_ROLES:
            hits = grp[role]
            if hits:
                return role, hits[0][:3], hits[0][3]
    return None, None, None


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
            if pg.parent is not None:
                clip = pg.visible_clip_main()
                if clip:
                    return ((clip[0] + clip[2]) / 2, (clip[1] + clip[3]) / 2)
            vw, vh = _viewport(pg)
            return (vw / 2, vh / 2) if vw and vh else None
        pt = _quad(pg, bid)
        if pt is None:
            try:
                pg.c.call("DOM.scrollIntoViewIfNeeded", {"backendNodeId": bid},
                          session_id=pg.session_id)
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
    bid = None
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


def expand_path(pg, segments, timeout_ms, frame=None):
    """Open a menu tree level by level: each segment is found under the previous one;
    a collapsed item is opened (click, then its toggle child, then ArrowRight), an open
    one left alone, the last one clicked once on its own row. Returns the steps taken.
    Raises NotFound naming the segment that never appeared (or the item that did not open)."""
    steps, scope = [], None
    for k, seg in enumerate(segments):
        last = k == len(segments) - 1
        deadline = time.time() + timeout_ms / 1000
        role = hit = hit_frame = None
        scrollers = {}
        while True:
            role, hit, hit_frame = _segment_match(pg, seg, scope, frame)
            if hit:
                break
            if time.time() >= deadline:
                break
            frames = [scope.pg] if scope is not None else pg.visible_frames(
                ttl=0.25, frame_sub=frame)
            moved_any = False
            all_done = bool(frames)
            for f in frames:
                state = scrollers.setdefault((f.session_id, f.frame_id), [None, False])
                if state[1]:
                    continue
                all_done = False
                try:
                    scope_bid = scope.resolve() if (scope is not None and scope.pg is f) else None
                    sb = state[0] or _expand_scroller(f, scope_bid)
                    state[0] = sb
                    info = f.call_on(sb, JS_SCROLL_INFO) if sb is not None else {}
                except Exception:
                    info, sb = {}, None
                if not info:
                    state[1] = True
                    continue
                maxy, maxx = info.get("maxY", 0), info.get("maxX", 0)
                py, px = info.get("y", 0), info.get("x", 0)
                dx = dy = 0
                if maxy > py + 0.5:
                    dy = max(30, min((info.get("ch") or 300) * 0.85, maxy - py))
                elif maxx > px + 0.5:
                    dx = max(30, min((info.get("cw") or 300) * 0.85, maxx - px))
                else:
                    state[1] = True
                    continue
                pt = _scroller_point(f, sb)
                if pt is None:
                    state[1] = True
                    continue
                _wheel(pg, pt[0], pt[1], dx=dx, dy=dy)
                _settle(f, sb, quiet=0.04, timeout=0.5)
                moved_any = True
            if not moved_any:
                if all_done:
                    # every scroller is at its end already
                    pass
                time.sleep(POLL)
        if not hit:
            where = f" under {segments[k - 1]!r}" if k else ""
            raise NotFound(f"no tree/menu item named {seg!r}{where}")
        bid, name, props = hit
        level = props.get("level")
        try:
            level = int(level) if level is not None else _scope_level(hit_frame, bid)
        except (TypeError, ValueError):
            level = _scope_level(hit_frame, bid)
        expanded = props.get("expanded")
        if isinstance(expanded, str):
            expanded = expanded == "true"
        exp_attr = _aria_expanded(hit_frame, bid)
        if exp_attr is not None:
            expanded = exp_attr
        loc = by_backend(hit_frame, bid, f"{role} {name!r}")
        cur_scope = _ItemScope(hit_frame, bid, role, name, parent=scope, level=level)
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
                had = _has_children(hit_frame, bid)
                click(pg, loc, _remaining_ms(deadline))
                ok, new_bid = _wait_item_open(hit_frame, cur_scope, had, deadline)
                if ok:
                    action, via = "expanded", "click"
                    if new_bid:
                        cur_scope.bid = new_bid
                else:
                    tb = _find_toggle_bid(hit_frame, cur_scope.resolve() or bid)
                    if tb is not None:
                        tloc = by_backend(hit_frame, tb, f"toggle for {name!r}")
                        click(pg, tloc, _remaining_ms(deadline))
                        ok, new_bid = _wait_item_open(hit_frame, cur_scope, had, deadline)
                        if ok:
                            action, via = "expanded", "toggle"
                            if new_bid:
                                cur_scope.bid = new_bid
                    if action != "expanded":
                        cur = cur_scope.resolve() or bid
                        try:
                            hit_frame.c.call("DOM.focus", {"backendNodeId": cur},
                                             session_id=hit_frame.session_id)
                        except Exception:
                            pass
                        key(pg, "ArrowRight", frame=hit_frame)
                        ok, new_bid = _wait_item_open(hit_frame, cur_scope, had, deadline)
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
