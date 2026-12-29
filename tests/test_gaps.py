"""Every verified finding of the 2026-12-27 gap analysis, as at least one test.

IDs (A1, B1, …) are those of docs/superpowers/specs/2026-12-27-cross-stack-gap-analysis.md;
pages live in 2026-12-27-gap-repros/ next to it. All of them are fixed. A9 (Monaco) is tested
in test_input.py, D5 (WebSocket, SSE, worker and frame traffic in `capture`) in test_network.py.
"""
import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from .conftest import MOCK_KEYCHAIN, REPROS, free_port, script_server


@contextlib.contextmanager
def background(port, *args):
    """A chromectl command running next to the test; yields a function returning its output."""
    proc = subprocess.Popen([sys.executable, "-m", "chromectl", "--port", str(port), *map(str, args)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        yield lambda: proc.communicate(timeout=40)[0]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()


def value(jcli, tid, expr):
    got, rc = jcli("eval", tid, expr)
    assert rc == 0, got
    return got


# --- A. success is reported without checking the effect -----------------------------
def test_a1_fill_sets_a_date_or_fails(jcli, tab, repros):
    tid = tab(f"{repros}/form-fields-alert-popup.html")
    got, _ = jcli("fill", tid, "2026-12-27", "--selector", "#d")
    assert not got["ok"] or value(jcli, tid, "document.getElementById('d').value") == "2026-12-27", got


def test_a1_fill_reports_what_the_field_really_holds(jcli, tab, repros):
    tid = tab(f"{repros}/form-fields-alert-popup.html")
    got, rc = jcli("fill", tid, "12345", "--selector", "#m")
    assert rc == 1 and got["error"]["kind"] == "mismatch" and got["actual"] == "123", got


def test_a2_fill_never_writes_into_a_field_that_stole_the_focus(jcli, tab, repros):
    tid = tab(f"{repros}/fill-focus-trap.html")
    jcli("fill", tid, "Ada", "--selector", "#name")
    assert value(jcli, tid, "document.getElementById('email').value") == ""


def test_a3_type_fails_when_the_selector_cannot_take_focus(jcli, tab, repros):
    tid = tab(f"{repros}/type-unfocusable.html")
    jcli("fill", tid, "4111", "--selector", "#card")
    jcli("type", tid, "SECRET", "--selector", "#note")
    assert value(jcli, tid, "document.getElementById('card').value") == "4111"


def test_a5_fill_form_splits_after_the_selector(jcli, tab, repros):
    tid = tab(f"{repros}/fill-form-equals.html")
    got, rc = jcli("fill-form", tid, "--set", "input[name=user]=ada",
                   "--set", "input[name=pass]=s3cret", "--set", 'input[data-k="a=b"]=x=y')
    assert rc == 0, got
    assert value(jcli, tid, "[u.value, p.value, q.value]") == ["ada", "s3cret", "x=y"]


def test_a6_fill_form_does_not_submit_after_a_failed_field(jcli, tab, repros):
    tid = tab(f"{repros}/fill-form-equals.html")
    got, rc = jcli("fill-form", tid, "--set", "#nope=1", "--submit", "#u", "--timeout", "800")
    assert rc == 1, got
    assert got["ok"] is False and got["submitted"] is False
    assert got["error"]["kind"] == "timeout" and "#nope" in got["error"]["message"]
    assert value(jcli, tid, "document.activeElement.id") != "u", "the submit element was clicked"


def test_a6_fill_form_reports_ok_when_everything_worked(jcli, tab, repros):
    tid = tab(f"{repros}/fill-form-equals.html")
    got, rc = jcli("fill-form", tid, "--set", "#u=ada")
    assert rc == 0 and got.get("ok") is True, got


def _pages(jcli):
    """Ids of the open tabs. Pages only: Chrome's own extension workers come and go."""
    return {t["id"] for t in jcli("list")[0] if t["type"] == "page"}


def test_a7_open_fails_on_a_dns_error_and_leaves_no_tab(jcli, repros, tab):
    tab(f"{repros}/press-keys.html")
    before = _pages(jcli)
    got, rc = jcli("open", "https://no-such-host.invalid/")
    assert rc == 1 and got["ok"] is False, got
    assert got["error"]["kind"] == "navigation-failed"
    assert "ERR_NAME_NOT_RESOLVED" in got["error"]["message"]
    assert _pages(jcli) == before


def test_a7_goto_fails_on_a_refused_connection(jcli, repros, tab):
    tid = tab(f"{repros}/press-keys.html")
    got, rc = jcli("goto", tid, f"http://127.0.0.1:{free_port()}/")
    assert rc == 1 and got["error"]["kind"] == "navigation-failed", got
    assert "ERR_CONNECTION_REFUSED" in got["error"]["message"]


def test_a7_an_http_error_is_ok_with_its_status(jcli, repros, tab):
    tid = tab(f"{repros}/press-keys.html")
    got, rc = jcli("goto", tid, f"{repros}/missing.html")
    assert rc == 0 and got["ok"] is True and got.get("status") == 404 and got["loaded"] is True, got
    got, rc = jcli("open", f"{repros}/missing.html")
    jcli("close", got["id"])
    assert rc == 0 and got["ok"] is True and got.get("status") == 404 and got["loaded"] is True, got


def test_a7_a_good_page_reports_200(jcli, repros, tab):
    tid = tab(f"{repros}/press-keys.html")
    got, rc = jcli("goto", tid, f"{repros}/worker.html")
    assert rc == 0 and got.get("status") == 200 and got["loaded"] is True, got


def test_a8_press_space_toggles_a_checkbox(jcli, tab, repros):
    tid = tab(f"{repros}/press-keys.html")
    got, rc = jcli("press", tid, "Space", "--selector", "#c")
    assert rc == 0, got
    assert value(jcli, tid, "document.getElementById('c').checked") is True
    assert 'keydown " " Space 32' in value(jcli, tid, "document.getElementById('log').textContent")


@pytest.mark.parametrize("command", ["open", "goto"])
def test_a7_an_http_error_without_a_body_still_has_its_status(jcli, tab, repros, tmp_path, command):
    """Chrome shows its own error page for these, as it does when the network failed."""
    from .conftest import ReproHandler, serving

    class Empty(ReproHandler):
        def do_GET(self):
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()

    tid = tab(f"{repros}/press-keys.html")
    with serving(tmp_path, Empty) as base:
        got, rc = jcli(command, *([tid] if command == "goto" else []), f"{base}/x")
    if command == "open" and rc == 0:
        jcli("close", got["id"])
    assert rc == 0 and got["ok"] is True and got["status"] == 503 and got["loaded"] is True, got


@pytest.mark.parametrize("command", ["open", "goto"])
@pytest.mark.parametrize("url,hint", [("localhost:3000/a", "http://localhost:3000/a"),
                                      ("example.com:8443", "https://example.com:8443")])
def test_a7_a_host_and_port_is_not_a_scheme(jcli, tab, repros, command, url, hint):
    tid = tab(f"{repros}/press-keys.html")
    got, rc = jcli(command, *([tid] if command == "goto" else []), url)
    assert rc == 1 and got["error"]["kind"] == "bad-args" and hint in got["error"]["message"], got


def test_a7_open_rejects_something_that_is_not_a_url(jcli):
    """Chrome opens a blank tab for `example.com`; that used to be ok:true after 10 s."""
    before = _pages(jcli)
    got, rc = jcli("open", "example.com/page")
    assert rc == 1 and got["error"]["kind"] == "bad-args", got
    assert "https://example.com/page" in got["error"]["message"]
    assert _pages(jcli) == before


def test_a7_a_page_still_loading_is_not_reported_as_loaded(jcli, cli, slow_page):
    got, rc = jcli("open", slow_page)
    cli("close", got["id"])
    assert rc == 0 and got["loaded"] is False, got


@pytest.fixture
def slow_page():
    """A page whose first byte comes after `open` has given up waiting (10 s)."""
    port = free_port()
    folder = os.path.join(REPROS, "auth-load-race")
    with script_server(os.path.join(folder, "server.py"), "13", port, port=port):
        yield f"http://127.0.0.1:{port}/"


def test_a7_a_navigation_that_becomes_a_download_is_not_an_error(jcli, tab, server):
    tid = tab(f"{server}/index.html")
    started = time.time()
    got, rc = jcli("goto", tid, f"{server}/payload.bin")
    assert rc == 0 and got["loaded"] is False and "ERR_ABORTED" in got["error"], got
    assert time.time() - started < 5, "there is no load event to wait for"


# --- B. the wrong element is used, silently -----------------------------------------
def test_b1_a_ref_never_moves_to_another_record(jcli, tab, repros):
    tid = tab(f"{repros}/ref-drift-removed-row.html")
    jcli("snapshot", tid)
    assert jcli("click", tid, "--ref", "0")[1] == 0
    got, rc = jcli("click", tid, "--ref", "0")
    assert rc == 1 and got["error"]["kind"] == "not-found", got


def test_b2_a_ref_notices_that_its_node_was_recycled(jcli, tab, repros):
    tid = tab(f"{repros}/ref-drift-recycled-node.html")
    snap, _ = jcli("snapshot", tid)
    ref = next(e["ref"] for e in snap["elements"] if e["name"] == "Open Alice")
    assert jcli("click", tid, "--selector", "#sort")[1] == 0
    jcli("click", tid, "--ref", ref)
    assert "opened Dave" not in value(jcli, tid, "document.getElementById('log').textContent")


@pytest.mark.parametrize("how", [["--text", "Save", "--exact"], ["--role", "button", "--name", "Save"]],
                         ids=["text-exact", "role-name"])
def test_b3_an_exact_match_beats_a_substring(jcli, tab, repros, how):
    tid = tab(f"{repros}/text-exact-ignored.html")
    got, rc = jcli("click", tid, *how)
    assert rc == 0, got
    assert value(jcli, tid, "document.title") == "SAVE"


def test_b4_scrolling_does_not_change_which_match_is_clicked(jcli, tab, repros):
    tid = tab(f"{repros}/role-choice-by-scroll.html")
    jcli("click", tid, "--role", "button", "--name", "Edit")
    top = value(jcli, tid, "document.title")
    value(jcli, tid, "scrollTo(0, 99999)")
    jcli("click", tid, "--role", "button", "--name", "Edit")
    assert (top, value(jcli, tid, "document.title")) == ("FIRST", "FIRST")


def test_b5_a_tree_click_hits_the_items_own_row(jcli, tab, repros):
    tid = tab(f"{repros}/tree-parent-click.html")
    jcli("click", tid, "--role", "treeitem", "--name", "Parent")
    assert value(jcli, tid, "LOG") == ["p"]


def test_b6_a_snapshot_selector_finds_its_own_element(jcli, page):
    with page("/selectors.html") as tid:
        snap, _ = jcli("snapshot", tid)
        assert len(snap["elements"]) == 5, snap
        for n, e in enumerate(snap["elements"]):
            jcli("eval", tid, "window.HIT = ''; addEventListener('mousedown', "
                              "e => { const t = e.composedPath()[0]; "
                              "HIT = t.ariaLabel || t.textContent }, true)")
            got, rc = jcli("click", tid, "--selector", e["selector"], "--timeout", "1500")
            assert rc == 0 and value(jcli, tid, "HIT") == e["name"], (e, got)


# --- C. only one visible tab and one frame are modelled -----------------------------
@pytest.mark.parametrize("how", [["--role", "button", "--name", "Same"], ["--selector", "button:nth-of-type(3)"]],
                         ids=["role", "selector"])
def test_c1_a_background_tab_can_be_driven(jcli, tab, repros, how):
    tid = tab(f"{repros}/form-fields-alert-popup.html")
    tab(f"{repros}/press-keys.html")                 # takes the foreground
    started = time.time()
    got, rc = jcli("click", tid, *how, "--timeout", "5000", timeout=20)
    assert rc == 0, got
    assert time.time() - started < 4, "a background tab must not be slower"
    assert value(jcli, tid, "document.title") == "first"


def test_c1_a_background_tab_can_be_driven_through_the_daemon(chrome, state_env, tab, repros, short_tmp):
    tid = tab(f"{repros}/form-fields-alert-popup.html")
    tab(f"{repros}/press-keys.html")
    env = dict(state_env, HOME=str(short_tmp))
    cx = lambda *a: subprocess.run([sys.executable, "-m", "chromectl", "--port", str(chrome), *a],
                                   capture_output=True, text=True, timeout=60, env=env)
    assert cx("daemon", "start").returncode == 0
    try:
        started = time.time()
        p = cx("--daemon", "click", tid, "--role", "button", "--name", "Same", "--timeout", "5000", "--json")
        assert p.returncode == 0 and time.time() - started < 4, p.stdout + p.stderr
        assert cx("--daemon", "eval", tid, "document.title", "--json").stdout.strip() == '"first"'
    finally:
        cx("daemon", "stop")


def test_c2_an_alert_does_not_wedge_the_tab(jcli, tab, repros):
    tid = tab(f"{repros}/form-fields-alert-popup.html")
    got, _ = jcli("click", tid, "--selector", "#a", timeout=8)
    assert "dialog" in got, got
    assert jcli("eval", tid, "1 + 1", timeout=8) == (2, 0)


def test_c3_an_element_in_a_same_origin_frame_can_be_clicked(jcli, tab, repros):
    tid = tab(f"{repros}/same-origin-frame.html")
    snap, _ = jcli("snapshot", tid)
    ref = next(e["ref"] for e in snap["elements"] if e["name"] == "Same")
    got, rc = jcli("click", tid, "--ref", ref)
    assert rc == 0, got


def test_c3_snapshot_includes_a_cross_origin_frame(jcli, tab, repros):
    tid = tab(f"{repros}/cross-origin-frame.html")
    got, rc = jcli("snapshot", tid)
    assert rc == 0 and got["warnings"] == [], got
    alert = next(e for e in got["elements"] if e["name"] == "Alert")
    assert alert["frame"].endswith("/form-fields-alert-popup.html") and alert["frameId"], alert
    done, rc = jcli("click", tid, "--ref", alert["ref"])
    assert rc == 0 and done["dialog"][0]["type"] == "alert", done
    # the frame's id also works as a target of its own
    inner, rc = jcli("snapshot", alert["frameId"])
    assert rc == 0 and any(e["name"] == "Alert" for e in inner["elements"]), inner


def test_c3_snapshot_discloses_a_frame_it_cannot_read(chrome, tab, repros, monkeypatch):
    from chromectl import cli, dom
    tid = tab(f"{repros}/cross-origin-frame.html")
    c, _t = cli.connect("localhost", chrome, tid)
    try:
        monkeypatch.setattr(dom, "_build_frames", lambda root: [root])      # could not attach to it
        _els, _total, unreadable = dom.snapshot(dom.Page(c))
    finally:
        c.close()
    frame = next(u for u in unreadable if u["kind"] == "frame")
    assert frame["frameId"] and frame["width"] > 20, frame


def test_c4_wait_gone_sees_text_inside_a_frame(jcli, tab, repros):
    tid = tab(f"{repros}/same-origin-frame.html")
    got, rc = jcli("wait", tid, "--text", "Agree", "--gone", "--timeout", "1000")
    assert rc == 1 and got["error"]["kind"] == "timeout", got


def test_c5_a_click_reports_the_tab_it_opened(jcli, cli, tab, repros):
    tid = tab(f"{repros}/form-fields-alert-popup.html")
    before = _pages(jcli)
    got, _ = jcli("click", tid, "--selector", "#dl")
    new = _pages(jcli) - before
    for popup in new:
        cli("close", popup)
    assert new and any(popup in json.dumps(got) for popup in new), got


def test_c6_a_shadow_button_with_a_slotted_label_is_clickable(jcli, tab, repros):
    tid = tab(f"{repros}/slotted-button.html")
    got, rc = jcli("click", tid, "--role", "button", "--name", "Save", "--timeout", "2000")
    assert rc == 0, got
    assert value(jcli, tid, "LOG") == ["clicked"]


def test_c7_a_checkbox_covered_by_its_own_label_is_clickable(jcli, tab, repros):
    tid = tab(f"{repros}/form-fields-alert-popup.html")
    got, rc = jcli("click", tid, "--role", "checkbox", "--name", "Two", "--timeout", "1500")
    assert rc == 0, got
    assert value(jcli, tid, "document.getElementById('c2').checked") is True


# --- D. page and network events are lost --------------------------------------------
@pytest.mark.parametrize("seconds", [6, 3], ids=["during", "at-exit"])
def test_d1_intercept_blocks_every_concurrent_request(jcli, chrome, tab, traffic, seconds):
    tid = tab(f"{traffic.base}/burst")
    with background(chrome, "intercept", tid, "--block", "*/ads/*", "--max", seconds, "--json") as output:
        time.sleep(1.5)
        assert jcli("click", tid, "--text", "Go")[1] == 0
        report = json.loads(output())
    time.sleep(0.5)                                   # anything released on exit arrives now
    leaked = [r for r in traffic.seen() if "/ads/" in r]
    assert not leaked, f"{len(leaked)} of 20 blocked requests reached the server"
    assert report["counts"] == {"block": 20}, report["counts"]


def test_d2_capture_keeps_a_request_that_redirects(jcli, chrome, tab, traffic, tmp_path):
    tid = tab(f"{traffic.base}/burst")
    har = tmp_path / "c.har"
    with background(chrome, "capture", "--attach", tid, "--max", "5", "--quiet", "4", "--har", har) as output:
        time.sleep(1.5)
        assert jcli("click", tid, "--selector", "#pp")[1] == 0
        output()
    entries = json.loads(har.read_text())["log"]["entries"]
    assert ("POST", 303) in [(e["request"]["method"], e["response"]["status"]) for e in entries]


@pytest.mark.parametrize("name", ["worker.html", "cross-origin-frame.html"])
def test_d3_network_idle_settles_on_a_static_page(jcli, tab, repros, name):
    tid = tab(f"{repros}/press-keys.html")
    got, _ = jcli("goto", tid, f"{repros}/{name}", "--wait", "networkidle", "--timeout", "5")
    assert got["networkIdle"] is True, got


def test_d4_wait_network_idle_sees_a_request_already_in_flight(jcli, tab, traffic):
    tid = tab(f"{traffic.base}/burst")
    assert jcli("click", tid, "--selector", "#sl")[1] == 0
    assert jcli("wait", tid, "--network-idle")[1] == 0
    assert value(jcli, tid, "document.title") == "slowdone"


# --- E. reading drops content without saying so -------------------------------------
@pytest.mark.parametrize("name,content", [("read-cookie-banner.html", "Tax your vehicle"),
                                          ("read-thread.html", "Comment number 12")])
def test_e1_read_keeps_the_main_content_or_says_so(jcli, tab, repros, name, content):
    got, rc = jcli("read", tab(f"{repros}/{name}"))
    assert rc == 0, got
    assert content in got["markdown"] or got.get("hint") or got.get("warnings"), got["markdown"][:300]


def test_e2_text_sees_shadow_dom(jcli, tab, repros):
    got, _ = jcli("text", tab(f"{repros}/shadow-only.html"))
    assert "Account balance" in got["text"]


def test_e2_links_sees_shadow_dom(jcli, tab, repros):
    got, _ = jcli("links", tab(f"{repros}/shadow-only.html"))
    assert [link["href"] for link in got] == ["https://example.com/pay"]


@pytest.mark.parametrize("name", ["brackets.html", "markup-crash.html"])
def test_e3_text_prints_the_page_text_as_it_is(cli, jcli, tab, repros, name):
    tid = tab(f"{repros}/{name}")
    p = cli("text", tid)
    assert p.returncode == 0, p.stderr[-400:]
    assert p.stdout.strip() == value(jcli, tid, "document.body.innerText").strip()


@pytest.mark.parametrize("command,expected", [
    (["links"], "closing tag [/b] link"),
    (["snapshot"], "use [/b]"),
    (["a11y"], "use [/b]"),
    (["read"], "title [/b]"),
    (["eval", "document.body.innerText"], "BBCode closes bold with [/b]"),
    (["storage", "--set", "k[/b]=v[/b]"], "v[/b]"),
    (["storage", "--get", "k[/b]"], "v[/b]"),
    (["cookies", "--set", "c=v[/b]"], "v[/b]"),
    (["click", "--text", "use [/b]"], "use [/b]"),
    (["wait", "--text", "use [/b]"], "use [/b]"),
], ids=lambda x: " ".join(x) if isinstance(x, list) else "")
def test_e3_no_command_reads_page_data_as_markup(cli, tab, repros, command, expected):
    tid = tab(f"{repros}/markup-crash.html")
    if command == ["storage", "--get", "k[/b]"]:
        cli("storage", tid, "--set", "k[/b]=v[/b]", "--json")
    cli("eval", tid, "document.title = 'title [/b]'", "--json")
    p = cli(command[0], tid, *command[1:])
    assert p.returncode == 0, p.stderr[-600:]
    assert expected in p.stdout


@pytest.mark.parametrize("command", [
    "list", "goto {t} {u}#2", "reload {t}", "back {t}", "seo {t}", "html {t}", "text {t}",
    "hover {t} --text 'use [/b]'", "fill {t} [/b] --selector input", "type {t} [/b] --selector input",
    "emulate {t} --ua [/b]", "watch {t} --max 0.5", "console {t} --max 0.5", "intercept {t} --block '*[/b]*' --max 0.5",
    "capture --attach {t} --reload --max 2 --quiet 0.3", "perf --attach {t} --wait 0.5",
    "download {t} --wait 0.3 --dir {tmp}", "storage {t}", "cookies {t}", "raw {t} Page.getFrameTree",
    "run --target {t} --step 'eval document.title'",
])
def test_e3_a_url_and_title_with_brackets_break_no_command(cli, tab, repros, tmp_path, command):
    """Every one of these prints the tab's URL, its title, or a word of the user's."""
    import shlex
    url = f"{repros}/markup-crash.html?q=[/b]"
    tid = tab(url)
    cli("eval", tid, "document.title = 'title [/b]'; history.pushState(1, '', '#a'); "
                     "document.body.append(document.createElement('input'))", "--json")
    p = cli(*[w.format(t=tid, u=url, tmp=tmp_path) if "{" in w else w for w in shlex.split(command)])
    assert "Traceback" not in p.stderr and "MarkupError" not in p.stderr, p.stderr[-500:]
    assert p.returncode == 0 or command.startswith("download"), p.stdout + p.stderr


def test_e3_console_and_errors_keep_their_brackets(cli, tab, repros):
    tid = tab(f"{repros}/markup-crash.html")
    cli("eval", tid, "console.log('from [/b] the [pdf] page')", "--json")
    p = cli("console", tid, "--max", "1")
    assert p.returncode == 0 and "from [/b] the [pdf] page" in p.stdout, p.stdout + p.stderr[-400:]
    p = cli("click", tid, "--selector", "input[name=user]", "--timeout", "300")
    assert p.returncode == 1 and "input[name=user]" in p.stderr, p.stderr


def test_e4_a_full_screenshot_shows_the_page_below_16384_px(jcli, tab, repros, tmp_path):
    from .conftest import ReproHandler, serving
    tid = tab(f"{repros}/full-screenshot-tall.html")
    assert jcli("screenshot", tid, "--full", "--out", tmp_path / "x.png")[1] == 0
    with serving(tmp_path, ReproHandler) as shots:       # Chrome decodes the PNG for us
        pixel, band = value(jcli, tid, f"""(async () => {{
          const blob = await (await fetch('{shots}/x.png')).blob();
          const bmp = await createImageBitmap(blob, 700, 17900, 1, 1);
          const ctx = new OffscreenCanvas(1, 1).getContext('2d'); ctx.drawImage(bmp, 0, 0);
          const div = [...document.querySelectorAll('div')].find(d => d.textContent.startsWith('BAND 17'));
          return ['rgb(' + [...ctx.getImageData(0, 0, 1, 1).data].slice(0, 3).join(', ') + ')',
                  getComputedStyle(div).backgroundColor];
        }})()""")
    assert pixel == band


def test_e5_a_capped_snapshot_says_so(jcli, cli, tab, repros):
    tid = tab(f"{repros}/brackets.html")
    got, rc = jcli("snapshot", tid)
    assert rc == 0 and (got["count"], got.get("total"), got.get("truncated")) == (3, 3, False), got
    got, rc = jcli("snapshot", tid, "--max", "2")
    assert rc == 0 and (got["count"], got["total"], got["truncated"]) == (2, 3, True), got
    assert "2 of 3" in cli("snapshot", tid, "--max", "2").stdout


def test_e6_a_hidden_control_does_not_slow_the_snapshot(jcli, tab, repros):
    tid = tab(f"{repros}/snapshot-hidden-control-3s.html")
    jcli("snapshot", tid)                               # the first one builds the AX cache
    started = time.time()
    got, rc = jcli("snapshot", tid)
    assert rc == 0 and [e["name"] for e in got["elements"]] == ["Shown"], got
    assert time.time() - started < 1.5


def test_e7_snapshot_warns_about_a_large_canvas(jcli, cli, page):
    with page("/canvas.html") as tid:
        got, rc = jcli("snapshot", tid)
        assert rc == 0, got
        assert [w["kind"] for w in got.get("warnings", [])] == ["canvas"], got
        assert "1000x600" in got["warnings"][0]["message"] and "screenshot" in got["warnings"][0]["message"]
        assert "canvas 1000x600" in cli("snapshot", tid).stdout


def test_e6_no_kind_of_unreachable_control_slows_the_snapshot(jcli, page):
    """visibility, inert, aria-hidden, content-visibility: none of these ever reaches the
    accessibility tree, so there is nothing to wait for."""
    with page("/hidden_controls.html") as tid:
        jcli("snapshot", tid)
        started = time.time()
        got, rc = jcli("snapshot", tid)
        assert rc == 0 and "Shown" in [e["name"] for e in got["elements"]], got
        assert "Ghost" not in [e["name"] for e in got["elements"]]
        assert time.time() - started < 1.5


def test_e7_a_plain_page_has_no_warnings(jcli, tab, repros):
    assert jcli("snapshot", tab(f"{repros}/press-keys.html"))[0]["warnings"] == []


# --- F. the CLI contract is inconsistent --------------------------------------------
def test_f1_close_succeeds(jcli, tab, repros):
    tid = tab(f"{repros}/press-keys.html")
    got, rc = jcli("close", tid)
    assert rc == 0 and got["ok"] is True and got["id"] == tid, got
    assert tid not in _pages(jcli)


def test_f1_close_does_not_abort_a_run(jcli, repros):
    got, rc = jcli("run", "--step", f"open {repros}/press-keys.html",
                   "--step", "close", "--step", "version")
    assert rc == 0 and got["ok"] is True, got


@pytest.fixture(scope="module")
def other(needs_chrome, state_env):
    """A second managed instance called 'other'. Yields its port."""
    port = free_port()
    run = lambda *args: subprocess.run([sys.executable, "-m", "chromectl", *map(str, args)],
                                       capture_output=True, text=True, timeout=90, env=state_env)
    p = run("start", "--name", "other", "--port", port, "--ephemeral",
            f"--chrome-arg={MOCK_KEYCHAIN}", "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    yield port
    run("stop", "other", "--purge", "--force")


def test_f2_a_run_step_goes_to_the_instance_it_names(jcli, other, repros):
    url = f"{repros}/press-keys.html?f2"
    got, rc = jcli("run", "--step", f"-i other open {url}", "--step", f"--port {other} eval location.href")
    here = [t["url"] for t in jcli("list")[0]]
    assert rc == 0, got
    assert url not in here, "the step ran in the default browser"
    assert got["results"][1]["result"] == url


def test_f2_each_instance_keeps_its_own_current_tab(jcli, cli, other, repros):
    got, rc = jcli("run", "--step", f"open {repros}/press-keys.html?here",
                   "--step", f"-i other open {repros}/press-keys.html?there",
                   "--step", "eval location.search", "--step", "-i other eval location.search")
    cli("close", got["results"][0]["result"]["id"])
    assert rc == 0, got
    assert [r["result"] for r in got["results"][2:]] == ["?here", "?there"]


def test_f2_an_unknown_instance_in_a_step_is_an_error(jcli):
    got, rc = jcli("run", "--step", "-i nosuch version")
    assert rc == 1 and got["results"][0]["error"]["kind"] == "no-instance", got


def test_f3_every_step_uses_the_current_tab(jcli, tab, repros):
    old = tab(f"{repros}/press-keys.html")
    tab(f"{repros}/polling.html")                       # now first in the list
    got, rc = jcli("run", "--target", old, "--step", "eval location.pathname",
                   "--step", 'eval "document.title + 1"', "--step", "text")
    assert rc == 0, got
    assert got["results"][0]["result"] == "/press-keys.html"
    assert got["results"][1]["result"] == "keys1"


@pytest.mark.parametrize("step,expected", [
    ("fill --selector #i main page text", "main page text"),
    ("type --selector #i main page text", "main page text"),
    ("press --selector #i a b", "ab"),
])
def test_f3_the_first_word_is_not_taken_for_a_tab(jcli, tab, repros, step, expected):
    tid = tab(f"{repros}/press-keys.html")
    got, rc = jcli("run", "--target", tid, "--step", step)
    assert rc == 0, got
    assert value(jcli, tid, "document.getElementById('i').value") == expected


def test_f3_a_step_can_still_name_its_tab_by_id(jcli, tab, repros):
    tid, other_tab = tab(f"{repros}/press-keys.html"), tab(f"{repros}/worker.html")
    got, rc = jcli("run", "--target", other_tab, "--step", f"fill {tid} hello --selector #i",
                   "--step", f"eval {tid[:12]} document.title")
    assert rc == 0, got
    assert got["results"][1]["result"] == "keys"
    assert value(jcli, tid, "document.getElementById('i').value") == "hello"


def test_f3_a_step_that_needs_a_tab_never_picks_one_by_itself(jcli, tab, repros):
    tid = tab(f"{repros}/press-keys.html")
    got, rc = jcli("run", "--step", "close")
    assert rc == 1 and got["results"][0]["error"]["kind"] == "bad-args", got
    assert tid in _pages(jcli)


def test_f2_a_step_uses_the_refs_of_the_runs_own_instance(state_env, other, repros):
    """Refs are filed per instance name; a run started with -i must look under that name."""
    def cx(*args):
        p = subprocess.run([sys.executable, "-m", "chromectl", "-i", "other", *args, "--json"],
                           capture_output=True, text=True, timeout=60, env=state_env)
        return json.loads(p.stdout)
    tid = cx("open", f"{repros}/text-exact-ignored.html")["id"]
    assert cx("snapshot", tid)["count"] == 2
    got = cx("run", "--target", tid, "--step", "click --ref 1", "--step", "eval document.title")
    assert got["ok"] is True and got["results"][1]["result"] == "SAVE", got


def test_f4_seo_json_is_valid(jcli, tab, repros):
    got, rc = jcli("seo", tab(f"{repros}/seo-long-description.html"))
    assert rc == 0 and got["desc"].startswith("Long description, with words and [brackets] inside.")


@pytest.mark.parametrize("args", [
    ["raw", "TAB", "Runtime.evaluate", '{"expression":"\'x\'.repeat(400)"}'],
    ["perf", "--attach", "TAB", "--reload", "--wait", "0.2"],
    ["proto", "Page.navigate"],
    ["proto", "Page"],
    ["proto"],
    ["dialog", "TAB", "--max", "0.5"],
    ["emulate", "TAB", "--clear"],
    ["capture", "--attach", "TAB", "--max", "1"],
    ["skill", "print"],
], ids=lambda a: " ".join(a[:2]))
def test_f4_every_command_prints_one_json_value(jcli, tab, repros, args):
    tid = tab(f"{repros}/press-keys.html")
    got, rc = jcli(*[tid if x == "TAB" else x for x in args])
    assert rc == 0 and got, got


@pytest.mark.parametrize("args,kind", [
    (["click", "--no-such-flag"], "bad-args"),
    (["no-such-command"], "bad-args"),
    (["fill"], "bad-args"),
    (["extract", "TAB", "--field", "x=["], "bad-args"),
    (["emulate", "TAB", "--geo", "abc"], "bad-args"),
    (["proto", "Nope"], "not-found"),
    (["proto", "Page.nope"], "not-found"),
    (["raw", "TAB", "Page.navigate", "{bad"], "bad-args"),
], ids=lambda a: " ".join(a[:2]) if isinstance(a, list) else a)
def test_f4_every_failure_is_json_too(jcli, tab, repros, args, kind):
    tid = tab(f"{repros}/press-keys.html")
    got, rc = jcli(*[tid if x == "TAB" else x for x in args])
    assert rc != 0 and got["ok"] is False and got["error"]["kind"] == kind, got


@pytest.mark.usefixtures("needs_chrome")
@pytest.mark.parametrize("extra", [["--proxy", "u:p@127.0.0.1:9"], ["--from-profile", "SRC"]],
                         ids=["proxy", "from-profile"])
def test_f4_start_prints_nothing_but_json(manage, tmp_path, extra):
    (tmp_path / "SRC").mkdir()
    port, name = free_port(), "json-start"
    p = manage("start", "--name", name, "--port", port, "--profile", tmp_path / "prof",
               f"--chrome-arg={MOCK_KEYCHAIN}", "--json",
               *[str(tmp_path / "SRC") if x == "SRC" else x for x in extra])
    manage("stop", name, "--purge", "--force")
    assert p.returncode == 0, p.stderr
    assert json.loads(p.stdout)["ok"] is True


def _leak_pref(profile):
    prefs = profile / "Default" / "Preferences"
    got = json.loads(prefs.read_text()) if prefs.exists() else {}
    return got.get("profile", {}).get("password_manager_leak_detection")


@pytest.mark.usefixtures("needs_chrome")
def test_a4_a_profile_chromectl_creates_has_no_leak_dialog(manage, tmp_path):
    """After a login with a breached password Chrome opens a dialog of its own that a
    headless caller cannot see, and swallows all input to the tab."""
    port, name, prof = free_port(), "leak-new", tmp_path / "prof"
    p = manage("start", "--name", name, "--port", port, "--profile", prof, f"--chrome-arg={MOCK_KEYCHAIN}")
    manage("stop", name)
    assert p.returncode == 0, p.stderr
    assert _leak_pref(prof) is False


@pytest.mark.usefixtures("needs_chrome")
def test_a4_restarting_by_name_does_not_change_the_users_profile_either(manage, tmp_path):
    """`start --name X` takes the directory from the registry when the last run was not stopped."""
    name, prof = "leak-again", tmp_path / "prof"
    prof.mkdir()
    try:
        for extra in (["--profile", prof], []):
            port = free_port()
            p = manage("start", "--name", name, "--port", port, *extra,
                       f"--chrome-arg={MOCK_KEYCHAIN}", "--json")
            assert p.returncode == 0, p.stderr
            inst = next(i for i in json.loads(manage("instances", "--json").stdout) if i["name"] == name)
            assert inst["profile"] == str(prof), "the premise: the second start reuses it"
            if extra:
                os.kill(inst["pid"], 9)                  # it died; nobody ran `stop`
                time.sleep(1)
    finally:
        manage("stop", name)
    assert _leak_pref(prof) is None


@pytest.mark.usefixtures("needs_chrome")
def test_a4_a_profile_the_user_already_had_is_not_changed(manage, tmp_path):
    port, name, prof = free_port(), "leak-own", tmp_path / "prof"
    prof.mkdir()
    p = manage("start", "--name", name, "--port", port, "--profile", prof, f"--chrome-arg={MOCK_KEYCHAIN}")
    manage("stop", name)
    assert p.returncode == 0, p.stderr
    assert _leak_pref(prof) is None


def test_f4_auth_load_of_a_file_that_is_not_json(jcli, tmp_path):
    bad = tmp_path / "state.json"
    bad.write_text("not json")
    got, rc = jcli("auth", "load", bad)
    assert rc == 1 and got["error"]["kind"] == "bad-args", got


def test_f4_a_failing_step_never_loses_the_batch(jcli, tab, repros):
    tid = tab(f"{repros}/press-keys.html")
    got, rc = jcli("run", "--keep-going", "--target", tid, "--step", "proto Nope",
                   "--step", "extract --field x=[", "--step", "eval document.title")
    assert rc == 1 and got["failed"] == 2, got
    assert [r["ok"] for r in got["results"]] == [False, False, True]


def test_f5_a_stuck_page_is_a_timeout_not_a_connection_problem(jcli, tab, repros):
    tid = tab(f"{repros}/press-keys.html")
    jcli("eval", tid, "setTimeout(() => { const t = Date.now(); while (Date.now() - t < 36000); }, 50)")
    time.sleep(0.5)
    got, rc = jcli("eval", tid, "1 + 1", timeout=60)
    assert rc == 1 and got["error"]["kind"] == "timeout", got


@pytest.fixture
def slow_site(tmp_path):
    """A site whose root page takes 1.5 s to answer, and a saved login for it."""
    port = free_port()
    state = tmp_path / "storage.json"
    folder = os.path.join(REPROS, "auth-load-race")
    with open(os.path.join(folder, "storage.json")) as f:
        state.write_text(f.read().replace("8860", str(port)))
    with script_server(os.path.join(folder, "server.py"), "1.5", port, port=port):
        yield f"http://localhost:{port}", state


def test_f6_auth_load_waits_for_the_page(jcli, cli, tab, slow_site):
    origin, state = slow_site
    got, rc = jcli("auth", "load", state)
    assert rc == 0 and got["origins"] == [origin], got
    for kept in got["tabs"]:
        cli("close", kept["id"])
    assert jcli("storage", tab(f"{origin}/other"), "--get", "tok")[0]["value"] == "L1"


def test_f6_auth_load_keeps_the_tab_that_holds_session_storage(jcli, cli, slow_site):
    """sessionStorage lives and dies with its tab, so closing that tab would throw it away
    right after reporting it restored."""
    origin, state = slow_site
    got, rc = jcli("auth", "load", state)
    assert rc == 0 and got["ok"] is True, got
    assert [t["origin"] for t in got["tabs"]] == [origin]
    tid = got["tabs"][0]["id"]
    assert jcli("storage", tid, "--session", "--get", "s")[0]["value"] == "S1"
    cli("close", tid)


def test_f6_auth_load_leaves_no_tab_behind_for_local_storage(jcli, server, tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"version": 1, "cookies": [], "origins": [
        {"origin": server, "localStorage": {"only": "local"}, "sessionStorage": {}}]}))
    before = _pages(jcli)
    got, rc = jcli("auth", "load", state)
    assert rc == 0 and got["origins"] == [server] and got["tabs"] == [], got
    assert _pages(jcli) == before


def test_f6_auth_load_never_writes_a_login_into_another_origin(jcli, server, tmp_path):
    """A site that redirects to its login host is on another origin by the time it loads."""
    with _redirecting_to(server) as origin:
        state = tmp_path / "state.json"
        state.write_text(json.dumps({"version": 1, "cookies": [], "origins": [
            {"origin": origin, "localStorage": {"secret": "x"}, "sessionStorage": {}}]}))
        got, rc = jcli("auth", "load", state)
    assert rc == 1 and got["skipped"][0]["origin"] == origin, got
    assert server in got["skipped"][0]["reason"]


@contextlib.contextmanager
def _redirecting_to(url):
    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", url + "/index.html")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", free_port()), Redirect)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}"
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_f6_auth_load_with_keep_tabs_restores_everything(jcli, cli, slow_site):
    origin, state = slow_site
    got, rc = jcli("auth", "load", state, "--keep-tabs")
    tid = next(t["id"] for t in jcli("list")[0] if t["url"].startswith(origin))
    kept, _ = jcli("storage", tid, "--session", "--get", "s")
    cli("close", tid)
    assert rc == 0 and got["ok"] is True and kept["value"] == "S1", got


def test_f6_an_unreachable_origin_fails_the_command(jcli, tmp_path):
    origin = f"http://127.0.0.1:{free_port()}"
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"version": 1, "cookies": [], "origins": [
        {"origin": origin, "localStorage": {"a": "1"}, "sessionStorage": {}}]}))
    got, rc = jcli("auth", "load", state)
    assert rc == 1 and got["ok"] is False and got["skipped"][0]["origin"] == origin, got


def test_f7_goto_timeout_limits_the_whole_command(jcli, tab, traffic):
    tid = tab(f"{traffic.base}/burst")
    started = time.time()
    jcli("goto", tid, f"{traffic.base}/slow", "--timeout", "1")
    assert time.time() - started < 2.5


# --- G. missing actions -------------------------------------------------------------
@pytest.mark.parametrize("name,path,check,want", [
    ("expand-below-fold.html", "Node Bottom > Child", "document.title", "child of Node Bottom"),
    ("trees-flat-and-nested.html", "Vegetables > Carrot", "document.getElementById('log').textContent",
     "veg;carrot;"),
])
def test_g_expand_opens_every_kind_of_tree(jcli, tab, repros, name, path, check, want):
    tid = tab(f"{repros}/{name}")
    got, rc = jcli("expand", tid, "--path", path, "--timeout", "1500")
    assert rc == 0, got
    assert value(jcli, tid, check) == want


# --- H. setup and defaults ----------------------------------------------------------
def test_h2_the_default_window_is_desktop_sized(jcli, tab, repros):
    tid = tab(f"{repros}/press-keys.html")
    width, height = value(jcli, tid, "[innerWidth, innerHeight]")
    assert width >= 1280 and height >= 720, (width, height)


# --- I. replay and perf -------------------------------------------------------------
def _burp(tmp_path, traffic, *headers, body="abc"):
    f = tmp_path / "req.txt"
    f.write_text("\r\n".join(["POST /echo HTTP/1.1", f"Host: {traffic.base[7:]}", *headers, "", body]))
    return f


@pytest.mark.parametrize("body", ["abcdefghij", "a"], ids=["longer", "shorter"])
def test_i_replay_sends_the_whole_new_body(jcli, traffic, tmp_path, body):
    req = _burp(tmp_path, traffic, "Content-Length: 3")
    got, rc = jcli("replay", "--burp", req, "--scheme", "http", "--body", body, "--timeout", "3", timeout=20)
    assert rc == 0, got
    assert got["response"]["body_preview"] == f"len={len(body)} body={body}"


def test_i_replay_keeps_a_content_length_the_user_asked_for(jcli, traffic, tmp_path):
    req = _burp(tmp_path, traffic, "Content-Length: 3")
    got, rc = jcli("replay", "--burp", req, "--scheme", "http", "--body", "abcdefghij",
                   "--set-header", "Content-Length: 5")
    assert rc == 0 and got["response"]["body_preview"] == "len=5 body=abcde", got


def test_i_perf_does_not_rate_a_missing_metric_as_good(jcli, tab, repros):
    tid = tab(f"{repros}/form-fields-alert-popup.html")
    got, rc = jcli("perf", "--attach", tid, "--wait", "0.2")
    assert rc == 0, got
    zeros = [k for k, m in got["metrics"].items() if k in ("LCP", "FCP", "TTFB") and not m["value"]]
    assert not [k for k in zeros if got["metrics"][k]["rating"] == "good"], got


def test_a7_a_page_that_is_still_loading_has_its_status(jcli, tab, tmp_path):
    """The document has arrived; an image on it never does."""
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/never.png":
                release.wait(30)
                return
            body = b"<title>half</title><p>text</p><img src=/never.png>"
            self.send_response(404 if self.path == "/missing" else 200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        got, rc = jcli("open", f"{base}/half")
        tid = got["id"]
        try:
            assert rc == 0 and got["loaded"] is False and got["status"] == 200, got
            got, rc = jcli("goto", tid, f"{base}/missing", "--timeout", "2")
            assert rc == 0 and got["loaded"] is False and got["status"] == 404, got
        finally:
            jcli("close", tid)
    finally:
        release.set()
        srv.shutdown()
