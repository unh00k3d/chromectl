"""Reading lane: flat-tree reading (E2), read fallback (E1), and tiled screenshots (E4).

The PNG tests need no browser: they build small images by hand and exercise the
join in chromectl/png.py. The rest drive a real headless Chrome.
"""
import json
import struct
import zlib

import pytest

from chromectl import png, reading

from .conftest import ReproHandler, serving


def value(jcli, tid, expr):
    got, rc = jcli("eval", tid, expr)
    assert rc == 0, got
    return got


# --- hand-built PNGs ---------------------------------------------------------
def _chunk(typ, data):
    return struct.pack(">I", len(data)) + typ + data + struct.pack(">I", zlib.crc32(typ + data) & 0xffffffff)


def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def _filter_row(raw, prev, ftype, bpp):
    out = bytearray(len(raw))
    for i, v in enumerate(raw):
        left = raw[i - bpp] if i >= bpp else 0
        up = prev[i] if prev is not None else 0
        upper_left = prev[i - bpp] if prev is not None and i >= bpp else 0
        if ftype == 0:
            pred = 0
        elif ftype == 1:
            pred = left
        elif ftype == 2:
            pred = up
        elif ftype == 3:
            pred = (left + up) // 2
        elif ftype == 4:
            pred = _paeth(left, up, upper_left)
        else:
            raise ValueError(ftype)
        out[i] = (v - pred) & 255
    return bytes([ftype]) + bytes(out)


def make_png(width, rows, filters, color_type=6, bit_depth=8):
    """Build a PNG by hand. `rows` are raw scanline byte strings (no filter byte)."""
    bpp = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type] * (bit_depth // 8)
    encoded = []
    prev = None
    for raw, ftype in zip(rows, filters):
        assert len(raw) == width * bpp
        encoded.append(_filter_row(raw, prev, ftype, bpp))
        prev = raw
    ihdr = struct.pack(">IIBBBBB", width, len(rows), bit_depth, color_type, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(b"".join(encoded))) + _chunk(b"IEND", b""))


def png_chunks(data):
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    out, pos = [], 8
    while pos < len(data):
        n = struct.unpack(">I", data[pos:pos + 4])[0]
        out.append((data[pos + 4:pos + 8], data[pos + 8:pos + 8 + n]))
        pos += 12 + n
    return out


def ihdr(data):
    for typ, body in png_chunks(data):
        if typ == b"IHDR":
            return struct.unpack(">IIBBBBB", body)
    raise AssertionError("no IHDR")


def idat(data):
    return b"".join(body for typ, body in png_chunks(data) if typ == b"IDAT")


ROWS_A_RGBA = [
    bytes([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]),
    bytes([13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24]),
]
ROWS_B_RGBA = [
    bytes([31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42]),
    bytes([43, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54]),
]


@pytest.mark.parametrize("first_filter", range(5))
def test_png_join_unfilters_first_row_for_every_filter_type(first_filter):
    tile_a = make_png(3, ROWS_A_RGBA, [0, 0])
    tile_b = make_png(3, ROWS_B_RGBA, [first_filter, 4])
    joined = png.join_pngs([tile_a, tile_b])
    assert png.png_size(joined) == (3, 4)
    w, h, pixels = png.decode_rgba(joined)
    assert (w, h) == (3, 4)
    assert pixels == b"".join(ROWS_A_RGBA + ROWS_B_RGBA)


def test_png_join_only_rewrites_the_first_row_of_later_tiles():
    tile_a = make_png(3, ROWS_A_RGBA, [0, 1])
    tile_b = make_png(3, ROWS_B_RGBA, [4, 3])
    joined = png.join_pngs([tile_a, tile_b])
    raw = zlib.decompress(idat(joined))
    stride = 3 * 4 + 1
    assert raw[0] == 0                      # A first row untouched (filter 0)
    assert raw[1 * stride] == 1             # A second row untouched
    assert raw[2 * stride] == 0             # B first row re-emitted with filter 0
    assert raw[3 * stride] == 3             # B second row untouched


@pytest.mark.parametrize("rgb_first", [True, False])
def test_png_join_handles_tiles_that_differ_in_colour_type(rgb_first):
    rows_rgb = [bytes([10, 20, 30, 40, 50, 60]), bytes([70, 80, 90, 100, 110, 120])]
    rows_rgba = [bytes([1, 2, 3, 4, 5, 6, 7, 8]),
                 bytes([9, 10, 11, 12, 13, 14, 15, 16])]
    rgb = make_png(2, rows_rgb, [1, 2], color_type=2)
    rgba = make_png(2, rows_rgba, [4, 3], color_type=6)
    tiles = [rgb, rgba] if rgb_first else [rgba, rgb]
    joined = png.join_pngs(tiles)
    assert ihdr(joined)[2:4] == (8, 6)      # bit depth 8, colour type RGBA
    w, h, pixels = png.decode_rgba(joined)
    assert (w, h) == (2, 4)
    rgb_as_rgba = [bytes([10, 20, 30, 255, 40, 50, 60, 255]),
                   bytes([70, 80, 90, 255, 100, 110, 120, 255])]
    if rgb_first:
        assert pixels == b"".join(rgb_as_rgba + rows_rgba)
    else:
        assert pixels == b"".join(rows_rgba + rgb_as_rgba)


# --- per-document collectors combine in Python ------------------------------
def test_reading_combiners_accept_more_than_one_document():
    assert reading.combine_text([{"text": "main"}, {"text": "frame"}]) == "main\nframe"
    links = reading.combine_links([
        {"host": "a.test", "links": [{"text": "A", "href": "https://x/1", "rel": ""}]},
        {"host": "b.test", "links": [{"text": "A again", "href": "https://x/1", "rel": ""},
                                     {"text": "B", "href": "https://x/2", "rel": ""}]},
    ])
    assert links["host"] == "a.test"
    assert [l["href"] for l in links["links"]] == ["https://x/1", "https://x/2"]
    specs = [{"name": "one", "all": False}, {"name": "many", "all": True}]
    assert reading.combine_extract(
        [{"one": None, "many": ["a"]}, {"one": "b", "many": ["c"]}], specs) == {
        "one": "b", "many": ["a", "c"]}
    seo = reading.combine_seo([
        {"h1": ["A"], "headings": {"h1": 1, "h2": 2, "h3": 0}, "images": 1, "imgsNoAlt": 0,
         "words": 10, "links": 2, "internal": 1, "external": 1, "nofollow": 0, "jsonld": ["X"]},
        {"h1": ["B"], "headings": {"h1": 1, "h2": 1, "h3": 3}, "images": 2, "imgsNoAlt": 1,
         "words": 5, "links": 1, "internal": 0, "external": 1, "nofollow": 1, "jsonld": ["Y"]},
    ])
    assert seo["h1"] == ["A", "B"] and seo["headings"] == {"h1": 2, "h2": 3, "h3": 3}
    assert (seo["images"], seo["imgsNoAlt"], seo["words"]) == (3, 1, 15)
    assert (seo["links"], seo["internal"], seo["external"], seo["nofollow"]) == (3, 1, 2, 1)
    assert seo["jsonld"] == ["X", "Y"]


# --- E2: flat tree reading ---------------------------------------------------
def _open_shadow_roots(jcli, tid):
    return value(jcli, tid, """(() => {
      let n = 0;
      const walk = r => { for (const el of r.querySelectorAll('*'))
        if (el.shadowRoot) { n++; walk(el.shadowRoot); } };
      walk(document); return n;
    })()""")


@pytest.mark.parametrize("path", ["/index.html", "/page2.html"])
def test_reading_without_shadow_keeps_the_native_results(jcli, page, path):
    with page(path) as tid:
        txt, rc = jcli("text", tid)
        assert rc == 0
        assert txt["text"] == value(jcli, tid, "document.body.innerText")

        links, rc = jcli("links", tid)
        assert rc == 0
        expected = value(jcli, tid, """(() => {
          const seen = new Set(), out = [];
          for (const a of document.querySelectorAll('a[href]')) {
            if (seen.has(a.href)) continue; seen.add(a.href);
            out.push({text: (a.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 100),
                      href: a.href, rel: a.rel || ''});
          }
          return out;
        })()""")
        assert links == expected

        html, rc = jcli("html", tid)
        assert rc == 0
        assert html["html"] == value(jcli, tid, "document.documentElement.outerHTML")
        assert "shadowRoots" not in html


def test_extract_without_shadow_keeps_the_present_result(jcli, page):
    with page("/index.html") as tid:
        got, rc = jcli("extract", tid, "--field", "title=h1", "--field", "prices=.price[]",
                       "--field", "skus=.price[]@data-sku")
        assert rc == 0, got
        assert got == {"title": "Hello fixture", "prices": ["9.99", "19.99"],
                       "skus": ["a1", "b2"]}


def test_text_sees_shadow_dom_by_the_flat_tree(jcli, page):
    with page("/read_shadow.html") as tid:
        got, rc = jcli("text", tid)
        assert rc == 0, got
        t = got["text"]
        assert "Host title" in t
        assert t.count("Slotted Title") == 1
        assert t.count("Slotted link") == 1
        assert t.count("Default Title") == 1
        assert t.count("Fallback body") == 1
        assert t.count("Fallback footer") == 2
        assert "Unassigned light child" not in t
        assert "Shadow link" in t
        assert "Nested outer" in t and "Nested inner text" in t
        assert "Closed secret text" not in t
        assert "Hidden display text" not in t
        assert "Hidden visibility text" not in t
        assert "Visible override" in t
        assert "Cell A\tCell B" in t and "Cell C\tCell D" in t
        assert "pre line 1\n  pre indented" in t
        assert "Before\nAfter" in t
        # order follows the flat tree, not the light DOM
        assert t.index("Slotted Title") < t.index("Default Title") < t.index("Nested outer")


def test_links_sees_shadow_dom_in_flat_tree_order(jcli, page, server):
    with page("/read_shadow.html") as tid:
        got, rc = jcli("links", tid)
        assert rc == 0, got
        assert [l["href"] for l in got] == [
            server + "/light", server + "/slotted", "https://example.com/shadow-link",
            "https://example.com/deep", "https://example.com/nested"]
        assert [l["text"] for l in got] == [
            "Light link", "Slotted link", "Shadow link", "Deep link", "Nested link"]


def test_extract_searches_shadow_roots_after_the_document(jcli, page):
    with page("/read_shadow.html") as tid:
        got, rc = jcli("extract", tid,
                       "--field", "title=h1",
                       "--field", "cardtitle=.card-title",
                       "--field", "deep=.deep",
                       "--field", "first=.dup",
                       "--field", "dups=.dup[]",
                       "--field", "cardtitles=.card-title[]",
                       "--field", "slotted=#slotted-link@href",
                       "--field", "missing=.does-not-exist")
        assert rc == 0, got
        assert got["title"] == "Host title"
        assert got["cardtitle"] == "Slotted Title"
        assert got["deep"] == "Nested inner text"
        assert got["first"] == "Doc dup"
        # a selector matching the document keeps its present result
        assert got["dups"] == ["Doc dup"]
        # a selector only in shadow roots reaches every root in document order
        assert got["cardtitles"] == ["Slotted Title", "Default Title"]
        assert got["slotted"] == "/slotted"
        assert got["missing"] is None


def test_read_works_on_the_flat_tree_without_touching_the_page(jcli, page):
    page_probe = "[document.querySelectorAll('template').length, document.querySelectorAll('*').length]"
    with page("/read_shadow.html") as tid:
        before = value(jcli, tid, page_probe)
        got, rc = jcli("read", tid)
        assert rc == 0, got
        md = got["markdown"]
        for s in ("Host title", "Slotted Title", "Nested inner text", "Visible override"):
            assert s in md, (s, md[:500])
        for s in ("Closed secret text", "Unassigned light child"):
            assert s not in md
        after = value(jcli, tid, page_probe)
        assert after == before
        assert value(jcli, tid, "document.querySelectorAll('template').length") == 0


def test_read_sees_a_shadow_only_page(jcli, tab, repros):
    got, rc = jcli("read", tab(f"{repros}/shadow-only.html"))
    assert rc == 0, got
    assert "Account balance" in got["markdown"]
    assert got["source"] in ("article", "main", "page")


def test_html_includes_open_shadow_roots_as_declarative_templates(jcli, page):
    with page("/read_shadow.html") as tid:
        got, rc = jcli("html", tid)
        assert rc == 0, got
        assert got["shadowRoots"] == _open_shadow_roots(jcli, tid) == 4
        h = got["html"]
        assert h.startswith("<html") and got["chars"] == len(h)
        assert '<template shadowrootmode="open">' in h
        assert "Shadow link" in h and "Nested inner text" in h
        assert "Closed secret text" not in h


def test_html_out_includes_shadow_roots(jcli, page, tmp_path):
    with page("/read_shadow.html") as tid:
        out = tmp_path / "shadow.html"
        got, rc = jcli("html", tid, "--out", str(out))
        assert rc == 0, got
        assert got["shadowRoots"] == 4 and got["out"] == str(out)
        assert '<template shadowrootmode="open">' in out.read_text()


def test_seo_counts_the_flat_tree(jcli, page):
    with page("/read_shadow.html") as tid:
        got, rc = jcli("seo", tid)
        assert rc == 0, got
        assert got["h1"] == ["Host title"]
        assert got["headings"] == {"h1": 1, "h2": 3, "h3": 0}
        assert (got["images"], got["imgsNoAlt"]) == (3, 2)
        assert (got["links"], got["internal"], got["external"]) == (6, 2, 4)
        txt, _ = jcli("text", tid)
        assert got["words"] == len(txt["text"].split())


# --- E1: read keeps the main content or falls back --------------------------
def test_read_article_with_a_large_nav_stays_an_article(jcli, page):
    with page("/read_article_nav.html") as tid:
        got, rc = jcli("read", tid)
        assert rc == 0, got
        assert got["source"] == "article"
        assert "The Quiet Lighthouse" in got["markdown"]
        assert "lighthouse keeper climbed" in got["markdown"]
        assert "Navigation item" not in got["markdown"]
        assert "hint" not in got


def test_read_normal_blog_post_stays_an_article(jcli, page):
    with page("/read_blog.html") as tid:
        got, rc = jcli("read", tid)
        assert rc == 0, got
        assert got["source"] == "article"
        assert "ordinary blog post" in got["markdown"]
        assert "hint" not in got


def test_read_cookie_banner_keeps_the_real_content(jcli, tab, repros):
    got, rc = jcli("read", tab(f"{repros}/read-cookie-banner.html"))
    assert rc == 0, got
    assert "Tax your vehicle" in got["markdown"]
    assert got["source"] in ("main", "article")
    if got["source"] == "main":
        assert "We use some essential cookies" not in got["markdown"]
        assert got.get("hint")


def test_read_thread_keeps_its_comments_and_falls_back(jcli, tab, repros):
    got, rc = jcli("read", tab(f"{repros}/read-thread.html"))
    assert rc == 0, got
    assert "Comment number 12" in got["markdown"]
    assert got["source"] in ("main", "page", "article")


def test_read_forum_thread_keeps_all_forty_comments(jcli, page):
    with page("/read_forum.html") as tid:
        got, rc = jcli("read", tid)
        assert rc == 0, got
        md = got["markdown"]
        assert "Comment number 0" in md and "Comment number 39" in md
        assert got["source"] == "page"
        hint = got.get("hint")
        assert hint and hint.rstrip().endswith(".") and "\n" not in hint


def test_read_table_is_never_empty(jcli, page):
    with page("/read_table.html") as tid:
        got, rc = jcli("read", tid)
        assert rc == 0, got
        md = got["markdown"]
        assert md.strip()
        assert "Product Alpha" in md and "10,123" in md
        assert got["source"] in ("article", "main", "page")


def test_read_home_with_only_headings_and_links_is_never_empty(jcli, page):
    with page("/read_home.html") as tid:
        got, rc = jcli("read", tid)
        assert rc == 0, got
        md = got["markdown"]
        assert md.strip()
        assert "Welcome to the Home Page" in md and "Alpha section" in md
        assert got["source"] in ("article", "main", "page")


def test_read_keeps_br_text_and_link_lists(jcli, page):
    with page("/read_breaks.html") as tid:
        got, rc = jcli("read", tid)
        assert rc == 0, got
        md = got["markdown"]
        for s in ("First line here", "Second line here", "Third line here",
                  "Only link one", "Only link two", "Only link three"):
            assert s in md, (s, md)


def test_read_human_prints_the_fallback_hint_on_stderr(cli, jcli, page):
    with page("/read_forum.html") as tid:
        got, rc = jcli("read", tid)
        assert rc == 0 and got.get("hint")
        p = cli("read", tid)
        assert p.returncode == 0, p.stderr
        assert got["hint"] in p.stderr


# --- E4: tiled full screenshots ---------------------------------------------
def test_screenshot_tile_height_respects_device_and_area_limits():
    from chromectl import cli
    assert cli._screenshot_tile_height(1000, 1) == 4000
    assert cli._screenshot_tile_height(1000, 2) == 4000
    eight = cli._screenshot_tile_height(1000, 8)
    assert eight * 8 <= 16384 and 1000 * 8 * eight * 8 <= 16_000_000
    assert eight == 240                                           # area cap (250), whole device px
    wide = cli._screenshot_tile_height(6000, 1)
    assert wide <= 4000 and 6000 * wide <= 16_000_000
    scaled_wide = cli._screenshot_tile_height(4000, 2)
    assert scaled_wide * 2 <= 16384
    assert (4000 * 2) * (scaled_wide * 2) <= 16_000_000


def sample_pixels(jcli, tid, png_path, tmp_path, coords):
    """Ask Chrome to decode 1x1 crops of the screenshot; no Python PNG decoder."""
    with serving(tmp_path, ReproHandler) as shots:
        return value(jcli, tid, f"""(async () => {{
          const blob = await (await fetch('{shots}/{png_path.name}')).blob();
          const out = [];
          for (const [x, y] of {json.dumps(coords)}) {{
            const bmp = await createImageBitmap(blob, x, y, 1, 1);
            const ctx = new OffscreenCanvas(1, 1).getContext('2d');
            ctx.drawImage(bmp, 0, 0);
            const d = ctx.getImageData(0, 0, 1, 1).data;
            out.push('rgb(' + [d[0], d[1], d[2]].join(', ') + ')');
          }}
          return out;
        }})()""")


def band_colour(jcli, tid, index):
    return value(jcli, tid, f"getComputedStyle(document.querySelectorAll('.band')[{index}]).backgroundColor")


def test_full_screenshot_short_page_keeps_one_tile_and_reports_size(jcli, page, tmp_path):
    with page("/index.html") as tid:
        out = tmp_path / "short.png"
        got, rc = jcli("screenshot", tid, "--full", "--out", str(out))
        assert rc == 0, got
        w, h = png.png_size(out.read_bytes())
        assert (got["width"], got["height"]) == (w, h)


def test_full_screenshot_tiles_tall_page_without_repeating_the_header(jcli, page, tmp_path):
    with page("/read_tall.html") as tid:
        out = tmp_path / "tall.png"
        got, rc = jcli("screenshot", tid, "--full", "--out", str(out))
        assert rc == 0, got
        w, h = png.png_size(out.read_bytes())
        assert (got["width"], got["height"]) == (w, h)
        assert h == 20030                    # 30px sticky + 20 * 1000px bands

        # y=5 is the fixed header; tile boundaries must show band colours instead
        ys = [5, 4005, 8005, 12005, 16005, 4020, 4040, 19990]
        samples = sample_pixels(jcli, tid, out, tmp_path, [(10, y) for y in ys])
        assert samples[0] == "rgb(255, 0, 0)"
        for y, sample in zip(ys[1:], samples[1:]):
            idx = (y - 30) // 1000
            assert sample == band_colour(jcli, tid, idx), (y, sample)
            assert sample not in ("rgb(255, 0, 0)", "rgb(0, 0, 255)")


def test_full_screenshot_restores_the_scroll_position(jcli, page, tmp_path):
    with page("/read_tall.html") as tid:
        value(jcli, tid, "scrollTo(0, 777); scrollY")
        out = tmp_path / "scrolled.png"
        got, rc = jcli("screenshot", tid, "--full", "--out", str(out))
        assert rc == 0, got
        assert value(jcli, tid, "[scrollX, scrollY]") == [0, 777]


def test_full_screenshot_tiles_at_device_scale_factor_above_one(jcli, page, tmp_path):
    with page("/read_scale.html") as tid:
        out = tmp_path / "scale.png"
        # Overrides last only for the connection's session, so emulate and shoot in one run.
        res, rc = jcli("run", "--target", tid,
                       "--step", "emulate --width 400 --height 400 --scale 2",
                       "--step", "eval document.documentElement.clientWidth",
                       "--step", f"screenshot --full --out {out}")
        assert rc == 0, res
        got = res["results"][2]["result"]
        w, h = png.png_size(out.read_bytes())
        assert (got["width"], got["height"]) == (w, h)
        css_width = res["results"][1]["result"]     # 400, less the scrollbar where it takes room (Linux)
        assert 380 <= css_width <= 400
        assert (w, h) == (css_width * 2, 20000)     # css_width x 10000 CSS px at dpr 2
        # device y=18000 is past Chrome's 16384 device-px single-shot limit
        coords = [(10, 18000), (10, 15990), (10, 16010)]
        samples = sample_pixels(jcli, tid, out, tmp_path, coords)
        assert samples == [band_colour(jcli, tid, 9), band_colour(jcli, tid, 7),
                           band_colour(jcli, tid, 8)]


@pytest.mark.parametrize("dpr", [1, 1.25, 1.5, 2, 3])
def test_screenshot_tiles_end_on_whole_device_pixels(dpr):
    """Otherwise neighbouring tiles are each rounded their own way and the seam is off by one."""
    from chromectl import cli
    for width in (360, 1280, 1440, 2560):
        height = cli._screenshot_tile_height(width, dpr)
        assert height >= 1 and height == int(height) and height * dpr == int(height * dpr), (width, height)


def test_extract_reads_a_property_the_page_defined_itself(jcli, page):
    """A custom element's `value` is a JavaScript property; only the page's own world has it."""
    with page("/index.html") as tid:
        value(jcli, tid, """customElements.define('x-field', class extends HTMLElement {
              get value() { return 'from the class' } });
            document.body.append(document.createElement('x-field')); 1""")
        got, rc = jcli("extract", tid, "--field", "v=x-field@value")
        assert rc == 0 and got == {"v": "from the class"}, got
