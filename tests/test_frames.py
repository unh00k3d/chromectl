"""Frames lane: one frame-aware Page, coordinates, locators, refs, waits and reading (C3, C4)."""
import json
import re
import subprocess
import sys
import time

import pytest

CASES = [
    ("same", "/frame_same.html", False, "#sf"),
    ("cross", "/frame_cross.html", True, "#xf"),
]


def value(jcli, tid, expr):
    got, rc = jcli("eval", tid, expr)
    assert rc == 0, got
    return got


def iframe_target(jcli, tid, part="frame_inner.html"):
    cands = [t for t in jcli("list")[0]
             if t.get("type") == "iframe" and part in t.get("url", "")]
    own = [t for t in cands if t.get("parentId") == tid]
    assert own or cands, ("no iframe target for", tid, cands)
    return (own or cands)[0]["id"]


def frame_value(jcli, tid, cross, iframe_sel, expr):
    """Evaluate expr in the frame's own document (expr uses `document`)."""
    if cross:
        ft = iframe_target(jcli, tid)
        got, rc = jcli("eval", ft, expr)
        assert rc == 0, got
        return got
    return value(jcli, tid, f"(document => ({expr}))(document.querySelector({iframe_sel!r}).contentDocument)")


def frame_eval(jcli, tid, cross, iframe_sel, expr):
    if cross:
        ft = iframe_target(jcli, tid)
        got, rc = jcli("eval", ft, expr)
        assert rc == 0, got
        return got
    return value(jcli, tid, f"(document => ({expr}))(document.querySelector({iframe_sel!r}).contentDocument)")


def frame_url(server, cross, path="/frame_inner.html"):
    base = server.replace("127.0.0.1", "localhost") if cross else server
    return base + path


def button_point(jcli, tid, cross, iframe_sel, sel):
    origin = value(jcli, tid, """(() => {
      const f = document.querySelector(%r), fr = f.getBoundingClientRect(), cs = getComputedStyle(f);
      return [fr.x + parseFloat(cs.borderLeftWidth) + parseFloat(cs.paddingLeft),
              fr.y + parseFloat(cs.borderTopWidth) + parseFloat(cs.paddingTop)];
    })()""" % iframe_sel)
    if cross:
        ft = iframe_target(jcli, tid)
        r = value(jcli, ft, "(() => { const r = document.querySelector(%r).getBoundingClientRect();"
                            " return [r.x + r.width/2, r.y + r.height/2]; })()" % sel)
    else:
        r = value(jcli, tid, "(() => { const r = document.querySelector(%r).contentDocument"
                             ".querySelector(%r).getBoundingClientRect();"
                             " return [r.x + r.width/2, r.y + r.height/2]; })()" % (iframe_sel, sel))
    return origin[0] + r[0], origin[1] + r[1]


# --- locators, clicks, coordinates -------------------------------------------------
@pytest.mark.parametrize("case,path,cross,iframe_sel", CASES)
def test_click_and_locators_inside_frames(jcli, page, case, path, cross, iframe_sel):
    with page(path) as tid:
        got, rc = jcli("click", tid, "--selector", "#mbtn")
        assert rc == 0 and got["hit"].get("name") == "Main" and "frame" not in got["hit"], got
        assert value(jcli, tid, "document.getElementById('mres').textContent") == "main clicked"

        got, rc = jcli("click", tid, "--selector", "#fbtn")
        assert rc == 0, got
        assert got["matched"] == 1 and "frame_inner.html" in got["hit"]["frame"], got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fres').textContent") == "clicked"
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fbtn').dataset.clicks") == "1"

        got, rc = jcli("click", tid, "--text", "Same")
        assert rc == 0 and "frame_inner.html" in got["hit"]["frame"], got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fbtn').dataset.clicks") == "2"

        got, rc = jcli("click", tid, "--role", "button", "--name", "Save")
        assert rc == 0 and got["hit"].get("role") == "button", got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fres').textContent") == "saved"

        got, rc = jcli("click", tid, "--selector", "#fdeep")
        assert rc == 0, got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fres').textContent") == "deep"

        got, rc = jcli("click", tid, "--selector", "#fbtn", "--frame", "innerframe")
        assert rc == 0 and got["hit"].get("name") == "Same", got
        got, rc = jcli("click", tid, "--selector", "#fbtn", "--frame", "frame_")
        assert rc == 0, got
        got, rc = jcli("click", tid, "--selector", "#fbtn", "--frame", "innerframe", "--timeout", "500ms")
        assert rc == 0, got
        # restricted to the main frame, the frame's button is out of reach
        main_part = path.strip("/").replace(".html", "")
        got, rc = jcli("click", tid, "--selector", "#fbtn", "--frame", main_part, "--timeout", "500ms")
        assert rc == 1 and got["error"]["kind"] == "timeout", got

        x, y = button_point(jcli, tid, cross, iframe_sel, "#fbtn")
        got, rc = jcli("click", tid, "--at", f"{x:.2f},{y:.2f}")
        assert rc == 0, got
        assert got["hit"].get("name") == "Same" and "frame_inner.html" in got["hit"]["frame"], got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fbtn').dataset.clicks") == "6"


@pytest.mark.parametrize("case,path,cross,iframe_sel", CASES)
def test_inputs_and_forms_inside_frames(jcli, page, tmp_path, case, path, cross, iframe_sel):
    with page(path) as tid:
        got, rc = jcli("fill", tid, "--selector", "#finput", "hello")
        assert rc == 0 and got.get("verified") is True, got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('finput').value") == "hello"

        got, rc = jcli("type", tid, "--selector", "#fkey", "ab")
        assert rc == 0, got
        assert frame_value(jcli, tid, cross, iframe_sel, "document.getElementById('fkey').value") == "ab"
        got, rc = jcli("press", tid, "--selector", "#fkey", "Enter")
        assert rc == 0, got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fres').textContent") == "enterkey"
        got, rc = jcli("press", tid, "--selector", "#fkey", "x")
        assert rc == 0 and got["pressed"] == ["x"], got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fres').textContent") == "key:x"

        f = tmp_path / "a.txt"
        f.write_text("one")
        got, rc = jcli("upload", tid, "--selector", "#fup", str(f))
        assert rc == 0 and got["files"] == [str(f)], got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fup').files.length") == 1
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fup').files[0].name") == "a.txt"

        got, rc = jcli("hover", tid, "--selector", "#fhov")
        assert rc == 0, got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fres').textContent") == "hovered"
        got, rc = jcli("dblclick", tid, "--selector", "#fdbl")
        assert rc == 0, got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fres').textContent") == "dbl"
        got, rc = jcli("rightclick", tid, "--selector", "#fctx")
        assert rc == 0, got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fres').textContent") == "ctx"

        got, rc = jcli("fill-form", tid, "--set", "#minput=host", "--set", "#fuser=ada",
                       "--submit", "#fgo")
        assert rc == 0 and got["submitted"] is True, got
        assert value(jcli, tid, "document.getElementById('minput').value") == "host"
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fres').textContent") == "submitted:ada"

        got, rc = jcli("scroll", tid, "--selector", "#fbox", "--by", "40")
        assert rc == 0 and got["scrolled"]["y"] > 0, got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fbox').scrollTop") > 0
        got, rc = jcli("scroll", tid, "--selector", "#fdeep", "--into")
        assert rc == 0 and got["into"] == "selector '#fdeep'", got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "(() => { const r = document.getElementById('fdeep').getBoundingClientRect();"
                           " return r.top >= 0 && r.bottom <= innerHeight; })()") is True


def test_nested_frames_with_borders_padding_and_scrolling(jcli, page, server):
    with page("/frame_nested.html") as tid:
        got, rc = jcli("click", tid, "--selector", "#topbtn")
        assert rc == 0 and "frame" not in got["hit"], got
        assert value(jcli, tid, "document.getElementById('topres').textContent") == "top clicked"

        # inside the same-origin middle frame
        got, rc = jcli("click", tid, "--selector", "#midbtn")
        assert rc == 0, got
        assert "frame_mid.html" in got["hit"]["frame"], got
        assert value(jcli, tid, "document.querySelector('#mf').contentDocument"
                                ".getElementById('midres').textContent") == "mid clicked"

        # deep inside cross-origin -> same-origin -> main, below fold at every level
        got, rc = jcli("click", tid, "--selector", "#fdeep", "--timeout", "10s")
        assert rc == 0, got
        assert "frame_inner.html" in got["hit"]["frame"], got
        ft = iframe_target(jcli, tid)
        got, rc = jcli("eval", ft, "document.getElementById('fres').textContent")
        assert rc == 0 and got == "deep", got

        got, rc = jcli("click", tid, "--selector", "#fbtn", "--timeout", "10s")
        assert rc == 0, got
        got, rc = jcli("eval", ft, "document.getElementById('fres').textContent")
        assert rc == 0 and got == "clicked", got

        # a snapshot entry from the nested cross-origin frame is actionable by ref
        snap, rc = jcli("snapshot", tid)
        assert rc == 0, snap
        e = next(e for e in snap["elements"] if e["name"] == "Deep")
        assert "frame_inner.html" in e["frame"], e
        got, rc = jcli("click", tid, "--ref", e["ref"], "--timeout", "10s")
        assert rc == 0, got
        got, rc = jcli("eval", ft, "document.getElementById('fres').textContent")
        assert rc == 0 and got == "deep", got


def test_same_process_frame_inside_a_cross_origin_frame(jcli, page):
    with page("/frame_cross_nest.html") as tid:
        got, rc = jcli("click", tid, "--selector", "#fdeep", "--timeout", "10s")
        assert rc == 0 and "frame_inner.html" in got["hit"]["frame"], got
        outer = iframe_target(jcli, tid, "frame_mid.html")
        got, rc = jcli("eval", outer, "document.getElementById('nf').contentDocument"
                                      ".getElementById('fres').textContent")
        assert rc == 0 and got == "deep", got
        txt, rc = jcli("text", tid)
        assert rc == 0, txt
        assert txt["text"].index("Middle Frame") < txt["text"].index("Inner Frame")
        assert [f["url"].split("/")[-1] for f in txt["frames"]] == ["frame_mid.html", "frame_inner.html"]


@pytest.mark.parametrize("case,path,cross,iframe_sel", CASES)
def test_rank_exact_and_visible_across_frames(jcli, page, case, path, cross, iframe_sel):
    rpath = "/frame_rank_cross.html" if cross else "/frame_rank.html"
    with page(rpath) as tid:
        # exact "Save" in the frame beats substring "Save changes" in the main frame
        got, rc = jcli("click", tid, "--text", "Save")
        assert rc == 0 and "frame_inner.html" in got["hit"]["frame"], got
        assert frame_value(jcli, tid, cross, "#rf",
                           "document.getElementById('fres').textContent") == "saved"
        # --exact too
        got, rc = jcli("click", tid, "--text", "Save", "--exact")
        assert rc == 0 and "frame_inner.html" in got["hit"]["frame"], got
        # visible "Same" in the frame beats the hidden exact one in the main frame
        got, rc = jcli("click", tid, "--role", "button", "--name", "Same")
        assert rc == 0 and "frame_inner.html" in got["hit"]["frame"], got
        assert got["matched"] >= 1, got


def test_an_overlay_in_the_parent_refuses_the_frame_click(jcli, page):
    with page("/frame_overlay.html") as tid:
        got, rc = jcli("click", tid, "--selector", "#fbtn", "--timeout", "1200ms")
        assert rc == 1 and got["error"]["kind"] == "timeout", got
        msg = got["error"]["message"].lower()
        assert "obscured" in msg and "cover" in msg, got
        got = frame_value(jcli, tid, False, "#of",
                          "document.getElementById('fres').textContent")
        assert got == "idle", got


# --- refs and snapshot ------------------------------------------------------------
@pytest.mark.parametrize("case,path,cross,iframe_sel", CASES)
def test_snapshot_covers_frames_and_refs_act(jcli, page, server, case, path, cross, iframe_sel):
    with page(path) as tid:
        snap, rc = jcli("snapshot", tid)
        assert rc == 0, snap
        els = snap["elements"]
        main_i = next(i for i, e in enumerate(els) if e["name"] in ("Main", "Cross Host") or
                      (e["role"] == "button" and e["name"] == "Main"))
        frame_i = next(i for i, e in enumerate(els) if e["name"] == "Same")
        assert main_i < frame_i, els
        assert "frame" not in els[main_i], els[main_i]
        same = els[frame_i]
        assert same["frame"].endswith("/frame_inner.html") and same.get("frameId"), same
        assert same["inViewport"] is True, same
        deep = next(e for e in els if e["name"] == "Deep")
        assert deep.get("frame", "").endswith("/frame_inner.html"), deep
        assert deep["inViewport"] is False, deep
        field = next(e for e in els if e["name"] == "Frame field")
        assert field["role"] == "textbox", field
        if cross:
            assert not [w for w in snap["warnings"] if w["kind"] == "frame"], snap["warnings"]
            assert same["frameId"] in {t["id"] for t in jcli("list")[0]}, same

        got, rc = jcli("click", tid, "--ref", same["ref"])
        assert rc == 0, got
        assert "frame_inner.html" in got["hit"]["frame"], got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fres').textContent") == "clicked"

        got, rc = jcli("fill", tid, "--ref", field["ref"], "via ref")
        assert rc == 0 and got.get("verified") is True, got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('finput').value") == "via ref"


def test_snapshot_and_reading_skip_hidden_and_tiny_frames(jcli, page):
    with page("/frame_hidden.html") as tid:
        snap, rc = jcli("snapshot", tid)
        assert rc == 0, snap
        names = [e.get("name") for e in snap["elements"]]
        assert "Visible" in names, names
        assert "Same" not in names, names
        assert not any(e.get("frame") for e in snap["elements"]), snap["elements"]
        assert not any(w.get("kind") == "frame" for w in snap.get("warnings", [])), snap

        text, rc = jcli("text", tid)
        assert rc == 0 and "Visible Host" in text["text"], text
        assert "Inner Frame" not in text["text"], text
        assert "frames" not in text, text

        links, rc = jcli("links", tid)
        assert rc == 0 and not any("example.com/inner" in l["href"] for l in links), links

        ext, rc = jcli("extract", tid, "--field", "note=#note")
        assert rc == 0 and ext["note"] is None, ext


# --- waits -----------------------------------------------------------------------
@pytest.mark.parametrize("case,path,cross,iframe_sel", CASES)
def test_waits_cover_all_frames(jcli, page, server, case, path, cross, iframe_sel):
    with page(path) as tid:
        got, rc = jcli("wait", tid, "--selector", "#fbtn", "--timeout", "3s")
        assert rc == 0, got
        got, rc = jcli("wait", tid, "--text", "Inner Frame", "--timeout", "3s")
        assert rc == 0, got
        got, rc = jcli("wait", tid, "--selector", "#missing", "--timeout", "400ms")
        assert rc == 1 and got["error"]["kind"] == "timeout", got
        got, rc = jcli("wait", tid, "--selector", "#fbtn", "--frame", "missingframe",
                       "--timeout", "400ms")
        assert rc == 1 and got["error"]["kind"] == "timeout", got

        # --gone only when no frame matches
        got, rc = jcli("wait", tid, "--text", "Agree wording inside", "--gone", "--timeout", "600ms")
        assert rc == 1 and got["error"]["kind"] == "timeout", got
        frame_eval(jcli, tid, cross, iframe_sel, "(document.getElementById('agree').remove(), 1)")
        got, rc = jcli("wait", tid, "--text", "Agree wording inside", "--gone", "--timeout", "3s")
        assert rc == 0, got
        got, rc = jcli("wait", tid, "--selector", "#fbtn", "--gone", "--timeout", "600ms")
        assert rc == 1 and got["error"]["kind"] == "timeout", got
        frame_eval(jcli, tid, cross, iframe_sel, "(document.getElementById('fbtn').remove(), 1)")
        got, rc = jcli("wait", tid, "--selector", "#fbtn", "--gone", "--timeout", "3s")
        assert rc == 0, got

        # goto waits see frames too
        url = server + path
        got, rc = jcli("goto", tid, url, "--wait-for-text", "Inner Frame")
        assert rc == 0, got
        got, rc = jcli("goto", tid, url, "--wait-for-selector", "#fbtn")
        assert rc == 0, got


# --- dialogs and popups from a frame ------------------------------------------------
@pytest.mark.parametrize("case,path,cross,iframe_sel", CASES)
def test_dialogs_and_popups_from_frames(jcli, cli, page, case, path, cross, iframe_sel):
    with page(path) as tid:
        got, rc = jcli("click", tid, "--selector", "#fdlg", "--on-dialog", "accept",
                       "--dialog-text", "ok")
        assert rc == 0 and got.get("dialog"), got
        d = got["dialog"][0]
        assert d["type"] == "prompt" and d["message"] == "frame say", d
        assert d["action"] == "accepted" and d.get("text") == "ok", d
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fres').textContent") == "dlg:ok"

        got, rc = jcli("click", tid, "--selector", "#fdlg", "--timeout", "5s")
        assert rc == 0 and got["dialog"][0]["action"] == "dismissed", got

        before = {t["id"] for t in jcli("list")[0]}
        got, rc = jcli("click", tid, "--selector", "#fpop", "--timeout", "5s")
        assert rc == 0, got
        popped = got.get("opened") or []
        assert popped and popped[0]["url"].endswith("/frame_popup.html"), got
        now = {t["id"] for t in jcli("list")[0]}
        new_pages = now - before
        for pid in new_pages:
            cli("close", pid)
        assert popped[0]["id"] in new_pages, (popped, new_pages)


# --- reading ---------------------------------------------------------------------
@pytest.mark.parametrize("case,path,cross,iframe_sel", CASES)
def test_text_links_and_extract_cover_frames(jcli, page, server, case, path, cross, iframe_sel):
    with page(path) as tid:
        got, rc = jcli("text", tid)
        assert rc == 0, got
        marker = f"--- frame: {frame_url(server, cross)} ---"
        t = got["text"]
        assert marker in t, t
        assert t.index("Host") < t.index(marker) < t.index("Inner Frame"), t
        assert got.get("frames") and got["frames"][0]["url"] == frame_url(server, cross), got
        assert got["frames"][0]["chars"] > 0, got

        links, rc = jcli("links", tid)
        assert rc == 0, links
        hrefs = [l["href"] for l in links]
        main_href = "https://example.com/main" if not cross else "https://example.com/cross"
        assert hrefs.index(main_href) < hrefs.index("https://example.com/inner"), hrefs

        ext, rc = jcli("extract", tid, "--field", "shared=#shared", "--field", "sharedall=#shared[]",
                       "--field", "note=#note", "--field", "hrefs=a[]@href")
        assert rc == 0, ext
        assert ext["shared"] == "main shared", ext
        assert ext["sharedall"] == ["main shared", "frame shared"], ext
        assert "Frame body text" in ext["note"], ext
        assert ext["hrefs"][0] == main_href, ext
        assert "https://example.com/inner" in ext["hrefs"], ext


def _assert_read_demo(got):
    assert got["markdown"].strip(), got
    assert "Framed Help Article" in got["markdown"], got
    assert "configure the widget step by step" in got["markdown"], got
    combined = (got.get("source", "") + " " + got.get("hint", "")).lower()
    assert "frame" in combined, got
    assert "frame" in got.get("hint", "").lower(), got


def test_read_switches_to_a_large_frame_when_the_host_is_empty(jcli, page):
    with page("/frame_read_demo.html") as tid:
        got, rc = jcli("read", tid)
        assert rc == 0, got
        _assert_read_demo(got)
        assert "source" in got


def test_read_switches_to_a_large_cross_origin_frame_when_the_host_is_empty(jcli, page):
    with page("/frame_read_cross_demo.html") as tid:
        got, rc = jcli("read", tid)
        assert rc == 0, got
        _assert_read_demo(got)
        assert "source" in got


@pytest.mark.parametrize("path,cross", [
    ("/frame_read_host.html", False),
    ("/frame_read_cross_host.html", True),
])
def test_read_appends_substantial_frames_under_a_heading(jcli, page, server, path, cross):
    with page(path) as tid:
        got, rc = jcli("read", tid)
        assert rc == 0, got
        md = got["markdown"]
        main_phrase = "Main Cross Article" if cross else "Main Article"
        assert main_phrase in md and "Framed Help Article" in md, md
        assert md.index(main_phrase) < md.index("Framed Help Article"), md
        heading = re.search(r"^#{1,6} [^\n]*Frame[^\n]*", md, re.M)
        assert heading and frame_url(server, cross, "/frame_article.html") in heading.group(0), md
        assert got["source"] == "article", got


def test_expand_works_inside_frames(jcli, page):
    for cross, path in [(False, "/frame_expand.html"), (True, "/frame_expand_cross.html")]:
        with page(path) as tid:
            got, rc = jcli("expand", tid, "--path", "TreeRoot > TreeChild")
            assert rc == 0, got
            assert [s["segment"] for s in got["steps"]] == ["TreeRoot", "TreeChild"], got
            assert [s["action"] for s in got["steps"]] == ["expanded", "clicked"], got
            assert frame_value(jcli, tid, cross, "#ef",
                               "document.getElementById('fres').textContent") == "treechild"


@pytest.mark.parametrize("case,path,cross,iframe_sel", CASES)
def test_drag_from_the_main_frame_into_a_frame(jcli, page, case, path, cross, iframe_sel):
    with page(path) as tid:
        got, rc = jcli("drag", tid, "--selector", "#msrc", "--to-selector", "#fdst",
                       "--timeout", "5s")
        assert rc == 0, got
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('fres').textContent") == "dropped:from-main"


# --- run and daemon ---------------------------------------------------------------
@pytest.mark.parametrize("case,path,cross,iframe_sel", CASES)
def test_frames_work_in_run(jcli, page, case, path, cross, iframe_sel):
    with page(path) as tid:
        res, rc = jcli("run", "--target", tid,
                       "--step", "click --selector #fbtn",
                       "--step", "fill --selector #finput via-run",
                       "--step", "text")
        assert rc == 0, res
        click, fill, text = [r["result"] for r in res["results"]]
        assert "frame_inner.html" in click["hit"]["frame"], click
        assert fill.get("verified") is True, fill
        assert "--- frame: " in text["text"] and "Inner Frame" in text["text"], text
        assert frame_value(jcli, tid, cross, iframe_sel,
                           "document.getElementById('finput').value") == "via-run"

        snap, rc = jcli("snapshot", tid)
        assert rc == 0, snap
        ref = next(e["ref"] for e in snap["elements"] if e["name"] == "Save")
        res, rc = jcli("run", "--target", tid,
                       "--step", "snapshot",
                       "--step", f"click --ref {ref}")
        assert rc == 0, res
        assert "frame_inner.html" in res["results"][1]["result"]["hit"]["frame"], res


@pytest.fixture
def daemon(chrome, state_env, short_tmp):
    from .test_daemon import Daemon
    env = dict(state_env, HOME=str(short_tmp))
    p = subprocess.run([sys.executable, "-m", "chromectl", "daemon", "start"],
                       capture_output=True, text=True, timeout=30, env=env)
    assert p.returncode == 0, p.stdout + p.stderr
    sock = str(short_tmp / ".chromectl" / "daemon.sock")
    d = Daemon(env, sock, chrome)
    try:
        yield d
    finally:
        subprocess.run([sys.executable, "-m", "chromectl", "daemon", "stop"],
                       capture_output=True, text=True, timeout=30, env=env)


def test_frames_work_through_the_daemon(daemon, server):
    got, r = daemon.run("open", server + "/frame_cross.html")
    assert r["code"] == 0, got
    tid = got["id"]
    try:
        got, r = daemon.run("click", tid, "--selector", "#fbtn")
        assert r["code"] == 0 and "frame_inner.html" in got["hit"]["frame"], got
        got, r = daemon.run("snapshot", tid)
        assert r["code"] == 0 and any(e["name"] == "Same" and e.get("frameId")
                                      for e in got["elements"]), got
        got, r = daemon.run("text", tid)
        assert r["code"] == 0 and "--- frame: " in got["text"], got
        got, r = daemon.run("snapshot", tid)
        assert r["code"] == 0, got
        ref = next(e["ref"] for e in got["elements"] if e["name"] == "Save")
        got, r = daemon.run("click", tid, "--ref", ref)
        assert r["code"] == 0 and "frame_inner.html" in got["hit"]["frame"], got
    finally:
        daemon.run("close", tid)


# --- review findings ----------------------------------------------------------------
@pytest.mark.parametrize("path", ["/index.html", "/frame_same.html", "/frame_cross.html"])
def test_an_invalid_selector_is_named_at_once(jcli, page, path):
    with page(path) as tid:
        for cmd in ("wait", "click"):
            started = time.time()
            got, rc = jcli(cmd, tid, "--selector", "a[", "--timeout", "8s")
            assert rc == 1 and "valid selector" in got["error"]["message"], (cmd, got)
            assert time.time() - started < 4, cmd


@pytest.mark.parametrize("args", [
    ("text",), ("links",), ("read",), ("extract", "--field", "t=h1"), ("snapshot", "--no-save"),
    ("click", "--selector", "#fbtn", "--timeout", "1s"), ("wait", "--text", "Inner Frame", "--timeout", "1s")],
    ids=lambda a: a[0])
def test_a_frame_that_does_not_exist_is_an_error(jcli, page, args):
    with page("/frame_same.html") as tid:
        got, rc = jcli(args[0], tid, *args[1:], "--frame", "nosuchframe")
        assert rc == 1 and got["error"]["kind"] in ("not-found", "timeout"), got
        assert "nosuchframe" in got["error"]["message"] and "frame_inner.html" in got["error"]["message"], got


def test_frame_option_never_means_the_main_page(jcli, page):
    with page("/frame_same.html") as tid:
        got, rc = jcli("text", tid, "--frame", "frame_")        # is in the main URL, too
        assert rc == 0 and "Host Page" not in got["text"] and "Inner Frame" in got["text"], got
        got, rc = jcli("press", tid, "Enter", "--frame", "frame_inner")
        assert rc == 1 and got["error"]["kind"] == "bad-args", got
        got, rc = jcli("click", tid, "--at", "20,20", "--frame", "frame_inner")
        assert rc == 1 and got["error"]["kind"] == "bad-args", got


@pytest.mark.parametrize("case,path,cross,iframe_sel", CASES)
def test_typing_follows_the_real_focus_out_of_a_frame(jcli, page, case, path, cross, iframe_sel):
    """Every frame keeps an activeElement of its own; only one of them has the focus."""
    with page(path) as tid:
        assert jcli("click", tid, "--selector", "#finput")[1] == 0
        got, rc = jcli("type", tid, "in")
        assert rc == 0 and "finput" in got["focused"], got
        assert jcli("click", tid, "--selector", "#minput")[1] == 0
        got, rc = jcli("type", tid, "out", "--enter")
        assert rc == 0 and "minput" in got["focused"], got
        assert value(jcli, tid, "document.querySelector('#minput').value") == "out"
        assert frame_value(jcli, tid, cross, iframe_sel, "document.querySelector('#finput').value") == "in"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
@pytest.mark.parametrize("scale", ["0.5", "1.5"])
def test_a_scaled_frame_is_clicked_where_it_is(jcli, page, host, scale):
    with page(f"/frame_scaled.html?host={host}&scale={scale}") as tid:
        cross = host == "localhost"
        for sel, want in (("#fsave", "saved"), ("#fbtn", "clicked")):
            got, rc = jcli("click", tid, "--selector", sel, "--timeout", "5s")
            assert rc == 0, got
            assert frame_value(jcli, tid, cross, "#f", "document.querySelector('#fres').textContent") == want
        got, rc = jcli("fill", tid, "ada", "--selector", "#finput")
        assert rc == 0 and got["verified"] is True, got
        snap, _ = jcli("snapshot", tid, "--no-save")
        e = next(x for x in snap["elements"] if x["name"] == "Save")
        assert e["inViewport"] is True


def test_a_cross_origin_frame_in_a_shadow_root(jcli, page):
    with page("/frame_scaled.html?host=localhost&scale=1&shadow=1") as tid:
        got, rc = jcli("click", tid, "--text", "Save", "--timeout", "6s")
        assert rc == 0 and "frame_inner" in got["hit"]["frame"], got
        assert "Inner Frame" in jcli("text", tid)[0]["text"]


class _Frame:
    parent = "main"

    def __init__(self, result=None, error=None):
        self.result, self.error = result, error

    def eval(self, expr):
        if self.error:
            raise self.error
        return self.result


class _Main:
    def __init__(self, frames):
        self._f = frames

    def visible_frames(self, **_):
        return self._f

    def silent_frames(self, _sub=None):
        return []


def test_gone_is_not_believed_while_a_frame_cannot_be_asked():
    from chromectl import dom
    lost = RuntimeError("Cannot find context with specified id")
    with pytest.raises(dom.DomError):
        dom.wait_text(_Main([_Frame(False), _Frame(error=lost)]), "Loading", True, 300)
    dom.wait_text(_Main([_Frame(False), _Frame(False)]), "Loading", True, 2000)
    dom.wait_text(_Main([_Frame(error=lost), _Frame(True)]), "Loading", False, 300)


def test_snapshot_does_not_call_an_unreadable_page_empty(jcli, page, monkeypatch, chrome):
    from chromectl import cli, dom
    with page("/index.html") as tid:
        c, _t = cli.connect("localhost", chrome, tid)
        try:
            monkeypatch.setattr(dom, "_dom_snapshot", lambda pg: (_ for _ in ()).throw(ValueError("no")))
            with pytest.raises(ValueError):
                dom.snapshot(dom.Page(c))
        finally:
            c.close()


def test_closing_releases_what_the_frames_enabled(page, chrome):
    from chromectl import cli, dom
    with page("/frame_cross.html") as tid:
        c, _t = cli.connect("localhost", chrome, tid)
        try:
            pg = dom.Page(c)
            els, _, _ = dom.snapshot(pg)
            frames = pg.frames()
            child = frames[1]
            assert child.session_id and "Accessibility" in child._enabled
            assert pg.frames()[1] is child, "a frame that is still there keeps its helper world"
            pg.close()
            assert child._enabled == []
        finally:
            c.close()


@pytest.mark.parametrize("case,path,cross,iframe_sel", CASES)
def test_scroll_a_frame_as_a_whole(jcli, page, case, path, cross, iframe_sel):
    with page(path) as tid:
        got, rc = jcli("scroll", tid, "--to", "bottom", "--frame", "frame_inner")
        assert rc == 0 and got["scrolled"]["y"] > 100 and got["atEnd"] is True, got
        assert frame_value(jcli, tid, cross, iframe_sel, "document.scrollingElement.scrollTop") > 100
        assert value(jcli, tid, "scrollY") < 100


def test_click_waits_for_the_frame_itself(jcli, page):
    with page("/frame_same.html") as tid:
        value(jcli, tid, """setTimeout(() => { const f = document.createElement('iframe');
            f.name = 'late'; f.width = 400; f.height = 200; f.src = 'frame_inner.html';
            document.body.prepend(f); }, 1200), 1""")
        got, rc = jcli("click", tid, "--selector", "#fsave", "--frame", "late", "--timeout", "8s")
        assert rc == 0 and got["hit"]["name"] == "Save", got


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_navigated_is_about_the_page_not_a_frame(jcli, page, host):
    with page(f"/frame_scaled.html?host={host}&scale=1") as tid:
        value(jcli, tid, "document.querySelector('p').innerHTML = '<a id=in href=#x>in page</a>'")
        for sel in ("#fhash", "#fnav"):
            got, rc = jcli("click", tid, "--selector", sel, "--frame", "frame_inner")
            assert rc == 0 and got["navigated"] is False, (sel, got)
        assert jcli("wait", tid, "--text", "Framed Help Article", "--timeout", "4s")[1] == 0
        got, rc = jcli("click", tid, "--selector", "#in")
        assert rc == 0 and got["navigated"] is True, got


def test_gone_needs_a_frame_that_was_there(jcli, page):
    with page("/frame_same.html") as tid:
        got, rc = jcli("wait", tid, "--text", "Inner Frame", "--gone", "--frame", "typo", "--timeout", "1s")
        assert rc == 1 and "typo" in got["error"]["message"], got
        value(jcli, tid, "setTimeout(() => document.querySelector('#sf').remove(), 1500), 1")
        got, rc = jcli("wait", tid, "--text", "Inner Frame", "--gone", "--frame", "frame_inner", "--timeout", "8s")
        assert rc == 0, got


def test_gone_with_a_frame_that_is_hidden(jcli, page):
    with page("/frame_same.html") as tid:
        value(jcli, tid, "document.querySelector('#sf').style.display = 'none', 1")
        got, rc = jcli("wait", tid, "--text", "Inner Frame", "--gone", "--frame", "frame_inner", "--timeout", "3s")
        assert rc == 0, got


@pytest.mark.parametrize("busy_ms,timeout", [(12000, "5s"), (2500, "9s")])
def test_a_busy_cross_origin_frame_is_not_gone(jcli, page, busy_ms, timeout):
    """Its process does not answer, but the text is on the screen all the time."""
    with page("/frame_scaled.html?host=localhost&scale=1&src=frame_busy.html") as tid:
        assert jcli("wait", tid, "--text", "Loading the report", "--timeout", "5s")[1] == 0
        value(jcli, tid, f"frames[0].postMessage({busy_ms}, '*'), 1")
        got, rc = jcli("wait", tid, "--text", "Loading the report", "--gone", "--timeout", timeout)
        assert rc == 1 and got["error"]["kind"] == "timeout", got


def test_reading_names_a_frame_that_does_not_answer(jcli, page):
    with page("/frame_scaled.html?host=localhost&scale=1&src=frame_busy.html") as tid:
        value(jcli, tid, "frames[0].postMessage(15000, '*'), 1")
        got, rc = jcli("text", tid)
        assert rc == 0 and "Scaled host" in got["text"], got
        assert got["frames"][0]["error"] and "frame_busy.html (does not answer)" in got["text"], got
        got, rc = jcli("read", tid)
        assert rc == 0 and "does not answer" in got["hint"], got
        got, rc = jcli("snapshot", tid, "--no-save")
        assert rc == 0 and [w["kind"] for w in got["warnings"]] == ["frame"], got


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_drag_that_starts_in_a_frame(jcli, page, host):
    cross = host == "localhost"
    with page(f"/frame_scaled.html?host={host}&scale=1&src=frame_drag.html") as tid:
        def out():
            if cross:
                ft = iframe_target(jcli, tid, "frame_drag.html")
                return value(jcli, ft, "document.querySelector('#out').textContent")
            return value(jcli, tid, "document.querySelector('#f').contentDocument.querySelector('#out').textContent")
        got, rc = jcli("drag", tid, "--selector", "#knob", "--by", "60,0")
        assert rc == 0 and got["native"] is False and out() == "moved:60", (got, out())
        got, rc = jcli("drag", tid, "--selector", "#src", "--to-selector", "#dst")
        assert rc == 0 and got["native"] is True and out() == "dropped:from-frame", (got, out())
        got, rc = jcli("drag", tid, "--selector", "#src", "--to-selector", "#mdst")
        assert rc == 0 and got["native"] is True, got
        assert value(jcli, tid, "document.querySelector('#mdst').textContent") == "dropped:from-frame"
