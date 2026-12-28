"""Flat-tree reading: page-side collectors (one document each) and Python combiners.

Every JS function takes a ``document`` argument, so a later lane can evaluate it
in each frame's isolated world and combine the per-document results here. Today
there is one document per tab, so the combiners mostly pass one part through.
The page's own DOM is never modified.
"""
import json

# Shared helpers injected into each function. They rely only on the standard DOM
# already in the isolated world (getComputedStyle, Element.getHTML, shadow roots).
_JS_HELPERS = r"""
  const SKIP_TAGS = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'HEAD', 'TITLE']);
  const VOID_TAGS = new Set(['AREA', 'BASE', 'BR', 'COL', 'EMBED', 'HR', 'IMG', 'INPUT',
                             'LINK', 'META', 'PARAM', 'SOURCE', 'TRACK', 'WBR']);
  const BLOCK_DISPLAY = /^(block|flex|grid|list-item|table|flow-root)/;

  function htmlOpenTag(el) {
    const escA = s => String(s).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;');
    let s = '<' + el.tagName.toLowerCase();
    for (const a of Array.from(el.attributes || [])) s += ' ' + a.name + '="' + escA(a.value) + '"';
    return s + '>';
  }
  function styleOf(el) {
    try { return getComputedStyle(el); } catch (e) { return null; }
  }
  function flatKids(el) {
    if (!el || el.nodeType !== 1) return Array.from((el && el.childNodes) || []);
    if (el.tagName === 'SLOT') {
      let assigned = [];
      try { assigned = el.assignedNodes({flatten: true}); }
      catch (e) { assigned = el.assignedNodes ? el.assignedNodes() : []; }
      if (assigned && assigned.length) return Array.from(assigned);
      return Array.from(el.childNodes);
    }
    if (el.shadowRoot) return Array.from(el.shadowRoot.childNodes);
    return Array.from(el.childNodes);
  }
  function openRoots(doc) {
    const out = [];
    const walk = root => {
      for (const el of root.querySelectorAll('*')) {
        if (el.shadowRoot) { out.push(el.shadowRoot); walk(el.shadowRoot); }
      }
    };
    walk(doc);
    return out;
  }
  function hasShadow(doc) {
    return openRoots(doc).length > 0;
  }
  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    const s = styleOf(el);
    if (!s || s.display === 'none' || s.visibility === 'hidden' || s.visibility === 'collapse')
      return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }
  function flatTextOf(root, opts) {
    opts = opts || {};
    const skip = opts.skip || null;
    let out = '';
    const lineStart = () => out === '' || out.endsWith('\n');
    const breakLine = () => {
      out = out.replace(/[ \t]+$/g, '');
      if (out && !out.endsWith('\n')) out += '\n';
    };
    const tab = () => {
      out = out.replace(/ +$/g, '');
      if (out && !out.endsWith('\n') && !out.endsWith('\t')) out += '\t';
    };
    const write = (s, pre) => {
      if (!s) return;
      if (pre) { out += s; return; }
      let t = s.replace(/[ \t\n\r\f]+/g, ' ');
      if (lineStart() || out.endsWith('\t')) t = t.replace(/^ /, '');
      if (out.endsWith(' ') && t.startsWith(' ')) t = t.slice(1);
      if (t) out += t;
    };
    const walk = node => {
      if (node.nodeType === 3) {
        const parent = node.parentElement || (node.parentNode && node.parentNode.host) || null;
        if (parent) {
          const s = styleOf(parent);
          if (s && (s.display === 'none' || s.visibility === 'hidden' || s.visibility === 'collapse'))
            return;
          write(node.nodeValue || '', !!(s && /^pre/.test(s.whiteSpace || '')));
        } else {
          write(node.nodeValue || '', false);
        }
        return;
      }
      if (node.nodeType !== 1) {
        for (const c of Array.from(node.childNodes || [])) walk(c);
        return;
      }
      const el = node;
      if (SKIP_TAGS.has(el.tagName)) return;
      if (skip && el.matches && el.matches(skip)) return;
      const s = styleOf(el);
      if (s && s.display === 'none') return;
      const hidden = s && (s.visibility === 'hidden' || s.visibility === 'collapse');
      if (el.tagName === 'BR') {
        if (!hidden) { out = out.replace(/[ \t]+$/g, ''); out += '\n'; }
        return;
      }
      const display = s ? s.display : '';
      const pre = s && /^pre/.test(s.whiteSpace || '');
      const isCell = display === 'table-cell';
      const isBlock = !isCell && BLOCK_DISPLAY.test(display || '');
      if (isCell) tab();
      else if (isBlock) breakLine();
      for (const c of flatKids(el)) walk(c);
      if (isCell) {
        // the next cell adds its own tab
      } else if (isBlock) {
        breakLine();
      }
    };
    walk(root);
    return out.replace(/[ \t]+\n/g, '\n').replace(/\n+$/g, '').replace(/^[ \t\n]+/g, '');
  }
"""


def _fn(body):
    return "function(doc) {\n" + _JS_HELPERS + body + "\n}"


def _call(pg, js, own_world=True):
    return pg.eval(f"({js})(document)", own_world=own_world)


# --- text -------------------------------------------------------------------
TEXT_JS = _fn(r"""
  if (!hasShadow(doc)) {
    return {plain: true, text: doc.body ? (doc.body.innerText || '') : ''};
  }
  const root = doc.body || doc.documentElement;
  return {plain: false, text: flatTextOf(root)};
""")


def collect_text(pg):
    return _call(pg, TEXT_JS) or {}


def combine_text(parts):
    texts = []
    for part in parts:
        if not part:
            continue
        t = part.get("text") or ""
        if t:
            texts.append(t)
    return "\n".join(texts)


def _frames(pg, frame_sub=None):
    return pg.visible_frames(frame_sub=frame_sub)


def _safe(fn, frame, default):
    try:
        return fn(frame) or default
    except Exception:
        return default


def text_frames(pg, frame_sub=None):
    """Text of the main frame, then each visible frame under a marker; and their metadata."""
    frames = _frames(pg, frame_sub)
    silent = pg.silent_frames(frame_sub)
    if len(frames) == 1 and not silent:
        return combine_text([collect_text(frames[0])]), None
    main_part = collect_text(frames[0]) or {}
    main_text = main_part.get("text") or ""
    sections = [main_text] if main_text else []
    infos = []
    for f in frames[1:]:
        part = _safe(collect_text, f, {})
        t = part.get("text") or ""
        try:
            url = f.url()
        except Exception:
            url = f.display_url()
        infos.append({"url": url, "chars": len(t)})
        if t:
            sections.append(f"--- frame: {url} ---\n{t}")
    for url in silent:
        infos.append({"url": url, "chars": 0, "error": "the frame does not answer"})
        sections.append(f"--- frame: {url} (does not answer) ---")
    return "\n".join(sections), infos


def text(pg, frame_sub=None):
    return text_frames(pg, frame_sub)[0]


# --- links ------------------------------------------------------------------
LINKS_JS = _fn(r"""
  const host = (doc.location && doc.location.host) || '';
  const out = [];
  const record = a => out.push({
    text: (a.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 100),
    href: a.href, rel: a.rel || ''});
  if (!hasShadow(doc)) {
    for (const a of doc.querySelectorAll('a[href]')) record(a);
  } else {
    const seen = new Set();
    const walk = node => {
      if (node.nodeType === 1) {
        if (SKIP_TAGS.has(node.tagName)) return;
        if (node.matches && node.matches('a[href]') && !seen.has(node)) {
          seen.add(node);
          record(node);
        }
        for (const c of flatKids(node)) walk(c);
      } else if (node.nodeType === 9 || node.nodeType === 11) {
        for (const c of Array.from(node.childNodes || [])) walk(c);
      }
    };
    walk(doc.body || doc.documentElement);
  }
  return {host, links: out};
""")


def collect_links(pg):
    return _call(pg, LINKS_JS) or {}


def combine_links(parts):
    host = ""
    seen = set()
    links = []
    for part in parts:
        if not part:
            continue
        if not host:
            host = part.get("host", "")
        for link in part.get("links", []):
            href = link.get("href")
            if href in seen:
                continue
            seen.add(href)
            links.append(link)
    return {"host": host, "links": links}


def links(pg, frame_sub=None):
    frames = _frames(pg, frame_sub)
    if len(frames) == 1:
        return combine_links([collect_links(frames[0])])
    parts = [collect_links(frames[0])] + [_safe(collect_links, f, {}) for f in frames[1:]]
    return combine_links(parts)


# --- extract ----------------------------------------------------------------
EXTRACT_JS = _fn(r"""
  const specs = __SPECS__;
  const shadow = hasShadow(doc);
  const roots = shadow ? openRoots(doc) : [];
  const valueOf = (el, at) => {
    if (at) return el.getAttribute(at) ?? el[at] ?? null;
    if (!shadow) return (el.innerText || el.value || '').replace(/\s+/g, ' ').trim();
    return (flatTextOf(el) || el.value || '').replace(/\s+/g, ' ').trim();
  };
  const out = {};
  for (const s of specs) {
    const docEls = Array.from(doc.querySelectorAll(s.sel));
    let els = docEls;
    if (!els.length && roots.length) {
      if (s.all) {
        els = [];
        for (const r of roots) els.push(...r.querySelectorAll(s.sel));
      } else {
        for (const r of roots) {
          const m = r.querySelector(s.sel);
          if (m) { els = [m]; break; }
        }
      }
    } else if (!s.all) {
      els = docEls.length ? [docEls[0]] : [];
    }
    out[s.name] = s.all ? els.map(e => valueOf(e, s.attr))
                        : (els.length ? valueOf(els[0], s.attr) : null);
  }
  return out;
""")


def collect_extract(pg, specs):
    js = EXTRACT_JS.replace("__SPECS__", json.dumps(specs, ensure_ascii=False))
    # `@prop` may be the page's own property
    return pg.eval_document(js) or {}


def combine_extract(parts, specs):
    out = {}
    for s in specs:
        name = s["name"]
        vals = [p.get(name) for p in parts if p]
        if s["all"]:
            out[name] = [v for seq in vals for v in (seq or [])]
        else:
            out[name] = next((v for v in vals if v is not None), None)
    return out


def extract(pg, specs, frame_sub=None):
    frames = _frames(pg, frame_sub)
    if len(frames) == 1:
        return combine_extract([collect_extract(frames[0], specs)], specs)
    parts = [collect_extract(frames[0], specs)] + [
        _safe(lambda f: collect_extract(f, specs), f, {}) for f in frames[1:]]
    return combine_extract(parts, specs)


# --- read: flattened HTML copy for readability ------------------------------
READ_JS = _fn(r"""
  const DROP = new Set(['STYLE', 'SCRIPT', 'NOSCRIPT', 'TEMPLATE']);
  const CLEAN_SEL = 'nav, header, footer, aside, dialog, [role="dialog"], ' +
    '[id*="cookie" i], [class*="cookie" i], [id*="consent" i], [class*="consent" i], ' +
    '[id*="gdpr" i], [class*="gdpr" i], [id*="privacy" i], [class*="privacy" i]';
  const escText = s => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  const escAttr = s => String(s).replace(/&/g, '&amp;').replace(/"/g, '&quot;').replace(/</g, '&lt;');
  function openTag(el) {
    let s = '<' + el.tagName.toLowerCase();
    for (const a of Array.from(el.attributes || []))
      s += ' ' + a.name + '="' + escAttr(a.value) + '"';
    return s + '>';
  }
  function serialize(node) {
    if (node.nodeType === 3) return escText(node.nodeValue || '');
    if (node.nodeType !== 1) return '';
    const el = node;
    if (DROP.has(el.tagName)) return '';
    let s = openTag(el);
    if (VOID_TAGS.has(el.tagName)) return s;
    for (const c of flatKids(el)) s += serialize(c);
    return s + '</' + el.tagName.toLowerCase() + '>';
  }
  function findMain() {
    for (const sel of ['main', '[role="main"]']) {
      for (const el of doc.querySelectorAll(sel)) if (isVisible(el)) return el;
    }
    const arts = Array.from(doc.querySelectorAll('article')).filter(isVisible);
    return arts.length === 1 ? arts[0] : null;
  }
  const shadow = hasShadow(doc);
  const body = doc.body || doc.documentElement;
  const main = findMain();
  const visibleText = el => {
    if (!el) return '';
    return shadow ? flatTextOf(el) : (el.innerText || '');
  };
  return {
    url: (doc.location && doc.location.href) || '',
    html: serialize(doc.documentElement),
    hasMain: !!main,
    mainHtml: main ? serialize(main) : null,
    mainText: main ? visibleText(main) : null,
    bodyHtml: body ? serialize(body) : '',
    cleanText: main ? null : flatTextOf(body, {skip: CLEAN_SEL}),
    pageText: shadow ? flatTextOf(body) : (body ? (body.innerText || '') : ''),
    hasShadow: shadow,
  };
""")


def collect_read(pg):
    return _call(pg, READ_JS) or {}


def combine_read(parts):
    parts = [p for p in parts if p]
    if not parts:
        return {}
    if len(parts) == 1:
        return parts[0]
    base = dict(parts[0])
    extra_html = "".join(f"<div>{p.get('bodyHtml') or ''}</div>" for p in parts[1:] if p.get("bodyHtml"))
    extra_text = "\n".join(p.get("pageText") or "" for p in parts[1:] if p.get("pageText"))
    if extra_html:
        base["bodyHtml"] = (base.get("bodyHtml") or "") + extra_html
        base["html"] = (base.get("html") or "").replace("</body>", extra_html + "</body>")
    if extra_text:
        base["pageText"] = ((base.get("pageText") or "") + "\n" + extra_text).strip()
        if base.get("mainText") is not None:
            base["mainText"] = (base["mainText"] + "\n" + extra_text).strip()
    return base


def read_parts(pg, frame_sub=None):
    """[(frame Page, collect_read part)] for the main frame and each visible frame."""
    frames = _frames(pg, frame_sub)
    out = [(frames[0], collect_read(frames[0]) or {})]
    for f in frames[1:]:
        out.append((f, _safe(collect_read, f, {})))
    return out


def read_page(pg, frame_sub=None):
    parts = [p for _, p in read_parts(pg, frame_sub)]
    return combine_read(parts)


# --- html: declarative shadow roots -----------------------------------------
HTML_JS = _fn(r"""
  if (!hasShadow(doc)) return {html: doc.documentElement.outerHTML, shadowRoots: 0};
  const roots = openRoots(doc);
  const el = doc.documentElement;
  let inner;
  if (typeof el.getHTML === 'function') inner = el.getHTML({shadowRoots: roots});
  else inner = el.innerHTML;
  let open = htmlOpenTag(el);
  return {html: open + inner + '</' + el.tagName.toLowerCase() + '>',
          shadowRoots: roots.length};
""")


def collect_html(pg):
    return _call(pg, HTML_JS) or {}


def html(pg):
    return collect_html(pg)


# --- seo --------------------------------------------------------------------
SEO_JS = _fn(r"""
  const q = s => doc.querySelector(s);
  const qa = s => Array.from(doc.querySelectorAll(s));
  const meta = n => { const e = q('meta[name="' + n + '"]'); return e ? e.content : null; };
  const prop = n => { const e = q('meta[property="' + n + '"]'); return e ? e.content : null; };
  const title = (doc.title || '').trim();
  const desc = meta('description');
  const canonical = (q('link[rel="canonical"]') || {}).href || null;
  const robots = meta('robots');
  const viewport = meta('viewport');
  const lang = doc.documentElement.lang || null;
  const shadow = hasShadow(doc);
  let h1Els, h2n, h3n, imgs, links, text;
  if (!shadow) {
    h1Els = qa('h1'); h2n = qa('h2').length; h3n = qa('h3').length;
    imgs = qa('img'); links = qa('a[href]');
    text = doc.body ? (doc.body.innerText || '') : '';
  } else {
    const flat = [];
    const walk = node => {
      if (node.nodeType === 1) {
        if (SKIP_TAGS.has(node.tagName)) return;
        flat.push(node);
        for (const c of flatKids(node)) walk(c);
      } else if (node.nodeType === 9 || node.nodeType === 11) {
        for (const c of Array.from(node.childNodes || [])) walk(c);
      }
    };
    walk(doc.body || doc.documentElement);
    h1Els = flat.filter(e => e.tagName === 'H1');
    h2n = flat.filter(e => e.tagName === 'H2').length;
    h3n = flat.filter(e => e.tagName === 'H3').length;
    imgs = flat.filter(e => e.tagName === 'IMG');
    links = flat.filter(e => e.matches && e.matches('a[href]'));
    text = doc.body ? flatTextOf(doc.body) : '';
  }
  const h1 = h1Els.map(e => (shadow ? flatTextOf(e) : (e.innerText || '')).trim()).filter(Boolean);
  const headings = {h1: h1Els.length, h2: h2n, h3: h3n};
  const imgsNoAlt = imgs.filter(i => !i.getAttribute('alt')).length;
  const words = (text.match(/\S+/g) || []).length;
  const baseHref = (doc.location && doc.location.href) || '';
  const host = (doc.location && doc.location.host) || '';
  let internal = 0, external = 0, nofollow = 0;
  for (const a of links) {
    try {
      const u = new URL(a.href, baseHref);
      (u.host === host ? internal++ : external++);
    } catch (e) {}
    if (((a.rel || '') + '').includes('nofollow')) nofollow++;
  }
  const og = {title: prop('og:title'), description: prop('og:description'),
              image: prop('og:image'), type: prop('og:type'), url: prop('og:url')};
  const twitter = {card: meta('twitter:card'), title: meta('twitter:title'),
                   image: meta('twitter:image')};
  const hreflang = qa('link[rel="alternate"][hreflang]').map(l => ({lang: l.hreflang, href: l.href}));
  const ld = qa('script[type="application/ld+json"]').map(s => {
    try {
      const j = JSON.parse(s.textContent);
      return Array.isArray(j) ? j.map(x => x['@type']) : (j['@type'] || '?');
    } catch (e) { return 'PARSE_ERROR'; }
  });
  return {url: baseHref, title, titleLen: title.length, desc, descLen: desc ? desc.length : 0,
    canonical, robots, viewport, charset: doc.characterSet, lang, h1, headings,
    images: imgs.length, imgsNoAlt, words, links: links.length, internal, external, nofollow,
    og, twitter, hreflang, jsonld: ld.flat()};
""")


def collect_seo(pg):
    return _call(pg, SEO_JS) or {}


def combine_seo(parts):
    parts = [p for p in parts if p]
    if not parts:
        return {}
    if len(parts) == 1:
        return parts[0]
    base = dict(parts[0])
    base["headings"] = dict(base.get("headings") or {})
    base["h1"] = list(base.get("h1") or [])
    base["jsonld"] = list(base.get("jsonld") or [])
    for p in parts[1:]:
        base["h1"] += list(p.get("h1") or [])
        for k, v in (p.get("headings") or {}).items():
            base["headings"][k] = base["headings"].get(k, 0) + v
        for k in ("images", "imgsNoAlt", "words", "links", "internal", "external", "nofollow"):
            base[k] = base.get(k, 0) + p.get(k, 0)
        base["jsonld"] += list(p.get("jsonld") or [])
    return base


def seo(pg):
    return combine_seo([collect_seo(pg)])
