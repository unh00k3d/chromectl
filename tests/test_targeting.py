"""Targeting lane: refs, matching order, hit tests, tree rows, selectors and --at."""
import json
import struct
import subprocess
import sys
import time

import pytest

from .conftest import MOCK_KEYCHAIN, free_port


def value(jcli, tid, expr):
    got, rc = jcli("eval", tid, expr)
    assert rc == 0, got
    return got


def ref_of(snap, role, name):
    return next(e["ref"] for e in snap["elements"] if e["role"] == role and e["name"] == name)


def png_size(path):
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", data[16:24])


# --- refs (B1, B2) ---------------------------------------------------------
def test_refs_survive_state_changes(jcli, page):
    with page("/target_refs.html") as tid:
        snap, rc = jcli("snapshot", tid)
        assert rc == 0, snap
        check = ref_of(snap, "checkbox", "Agree")
        got, rc = jcli("click", tid, "--ref", check)
        assert rc == 0 and got["matched"] == 1, got
        assert value(jcli, tid, "document.getElementById('check').getAttribute('aria-checked')") == "true"
        got, rc = jcli("click", tid, "--ref", check)
        assert rc == 0, got
        assert value(jcli, tid, "document.getElementById('check').getAttribute('aria-checked')") == "false"

        snap, _ = jcli("snapshot", tid)
        tree = ref_of(snap, "treeitem", "Tree")
        assert jcli("click", tid, "--ref", tree)[1] == 0
        assert value(jcli, tid, "document.getElementById('tree').getAttribute('aria-expanded')") == "true"
        assert jcli("click", tid, "--ref", tree)[1] == 0
        assert value(jcli, tid, "document.getElementById('tree').getAttribute('aria-expanded')") == "false"

        snap, _ = jcli("snapshot", tid)
        inp = ref_of(snap, "textbox", "Name")
        assert jcli("fill", tid, "two", "--ref", inp)[1] == 0
        assert jcli("fill", tid, "three", "--ref", inp)[1] == 0
        assert value(jcli, tid, "document.getElementById('inp').value") == "three"


def test_a_ref_whose_name_changed_on_click_is_stale_and_says_the_new_name(jcli, page):
    with page("/target_refs.html") as tid:
        snap, _ = jcli("snapshot", tid)
        follow = ref_of(snap, "button", "Follow")
        got, rc = jcli("click", tid, "--ref", follow)
        assert rc == 0, got
        assert value(jcli, tid, "document.getElementById('res').textContent") == "followed"
        got, rc = jcli("click", tid, "--ref", follow)
        assert rc == 1 and got["error"]["kind"] == "not-found", got
        assert "Unfollow" in got["error"]["message"], got
        assert "run `snapshot` again" in got["error"]["message"], got


def test_a_ref_is_not_refound_when_the_name_was_never_unique(jcli, page):
    with page("/target_refs.html") as tid:
        snap, _ = jcli("snapshot", tid)
        dup = next(e["ref"] for e in snap["elements"] if e["name"] == "Same")
        jcli("eval", tid, "document.querySelectorAll('.dup').forEach("
                          "b => b.replaceWith(b.cloneNode(true)))")
        got, rc = jcli("click", tid, "--ref", dup)
        assert rc == 1 and got["error"]["kind"] == "not-found", got
        assert "run `snapshot` again" in got["error"]["message"], got


def test_a_ref_is_not_refound_when_the_pair_is_not_unique_now(jcli, page):
    with page("/target_refs.html") as tid:
        snap, _ = jcli("snapshot", tid)
        follow = ref_of(snap, "button", "Follow")
        jcli("eval", tid, "(() => { const b = document.getElementById('follow');"
                          " const n1 = document.createElement('button'); n1.textContent = 'Follow';"
                          " const n2 = document.createElement('button'); n2.textContent = 'Follow';"
                          " b.replaceWith(n1, n2); return 1 })()")
        got, rc = jcli("click", tid, "--ref", follow)
        assert rc == 1 and got["error"]["kind"] == "not-found", got
        assert "run `snapshot` again" in got["error"]["message"], got


# --- matching (B3, B4) -----------------------------------------------------
def test_matching_order_and_match_counts(jcli, page):
    with page("/target_matching.html") as tid:
        got, rc = jcli("click", tid, "--text", "Save")
        assert rc == 0 and got["matched"] == 1, got
        assert got["hit"]["name"] == "Save", got
        assert value(jcli, tid, "document.title") == "exact"

        value(jcli, tid, "document.title = ''")
        got, rc = jcli("click", tid, "--role", "button", "--name", "Save")
        assert rc == 0 and got["matched"] == 1, got
        assert got["hit"] == {"role": "button", "name": "Save"}, got
        assert value(jcli, tid, "document.title") == "exact"

        # No same-case exact match: two case-folded exact matches beat the substrings.
        value(jcli, tid, "document.title = ''")
        got, rc = jcli("click", tid, "--text", "sAvE")
        assert rc == 0 and got["matched"] == 2, got
        assert value(jcli, tid, "document.title") == "exact"

        value(jcli, tid, "document.title = ''")
        got, rc = jcli("click", tid, "--text", "Save", "--exact")
        assert rc == 0 and got["matched"] == 1, got
        assert value(jcli, tid, "document.title") == "exact"

        # --exact is case-sensitive: only the SAVE button matches this spelling.
        value(jcli, tid, "document.title = ''")
        got, rc = jcli("click", tid, "--text", "SAVE", "--exact")
        assert rc == 0 and got["matched"] == 1, got
        assert value(jcli, tid, "document.title") == "fold"


def test_matching_does_not_depend_on_scroll_and_prefers_visible(jcli, page):
    with page("/target_matching.html") as tid:
        got, rc = jcli("click", tid, "--role", "button", "--name", "Edit")
        assert rc == 0 and got["matched"] == 2, got
        assert value(jcli, tid, "document.title") == "first"

        value(jcli, tid, "document.title = ''; scrollTo(0, 99999)")
        got, rc = jcli("click", tid, "--role", "button", "--name", "Edit")
        assert rc == 0 and got["matched"] == 2, got
        assert value(jcli, tid, "document.title") == "first"

        value(jcli, tid, "document.title = ''; scrollTo(0, 0)")
        got, rc = jcli("click", tid, "--text", "Edit")
        assert rc == 0 and got["matched"] == 2, got
        assert value(jcli, tid, "document.title") == "first"

        value(jcli, tid, "document.title = ''")
        got, rc = jcli("click", tid, "--text", "Pick")
        assert rc == 0 and got["matched"] == 2, got
        assert value(jcli, tid, "document.title") == "picked"

        value(jcli, tid, "document.title = ''")
        got, rc = jcli("click", tid, "--selector", "button")
        assert rc == 0 and got["matched"] == 6, got
        assert got["hit"]["tag"] == "button" and got["hit"]["name"] == "Save as draft", got


def test_click_fill_hover_report_matched_and_hit(jcli, cli, page):
    with page("/target_refs.html") as tid:
        got, rc = jcli("click", tid, "--selector", ".dup")
        assert rc == 0 and got["matched"] == 2, got
        assert got["hit"] == {"tag": "button", "name": "Same"}, got
        p = cli("click", tid, "--selector", ".dup")
        assert p.returncode == 0 and "2 elements matched" in p.stdout, p.stdout

        got, rc = jcli("fill", tid, "two", "--selector", "#inp")
        assert rc == 0 and got["matched"] == 1, got
        assert got["hit"] == {"tag": "input", "name": "Name"}, got
        assert value(jcli, tid, "document.getElementById('inp').value") == "two"

        got, rc = jcli("hover", tid, "--selector", "#follow")
        assert rc == 0 and got["matched"] == 1, got
        assert got["hit"] == {"tag": "button", "name": "Follow"}, got


# --- hit test (C6, C7) -----------------------------------------------------
def test_hit_test_label_activation_and_refusals(jcli, page):
    with page("/target_hit.html") as tid:
        got, rc = jcli("click", tid, "--role", "checkbox", "--name", "Ok box")
        assert rc == 0, got
        assert value(jcli, tid, "document.getElementById('ok').checked") is True
        got, rc = jcli("click", tid, "--role", "checkbox", "--name", "Ok box")
        assert rc == 0, got
        assert value(jcli, tid, "document.getElementById('ok').checked") is False

        got, rc = jcli("click", tid, "--role", "checkbox", "--name", "Covered by other",
                       "--timeout", "800")
        assert rc == 1 and got["error"]["kind"] == "timeout", got
        assert "obscured" in got["error"]["message"], got
        assert value(jcli, tid, "document.getElementById('target2').checked") is False
        assert value(jcli, tid, "document.getElementById('other2').checked") is False

        got, rc = jcli("click", tid, "--role", "checkbox", "--name", "Disabled box",
                       "--timeout", "800")
        assert rc == 1 and got["error"]["kind"] == "timeout", got
        assert "disabled" in got["error"]["message"], got
        assert value(jcli, tid, "document.getElementById('dis').checked") is False


# --- tree rows (B5) --------------------------------------------------------
def test_tree_slotted_items_click_their_own_rows(jcli, page):
    with page("/target_tree_slotted.html") as tid:
        for name, expected in [("Parent", "p"), ("Child One", "c1"),
                               ("Grandchild", "g1"), ("Child Two", "c2")]:
            got, rc = jcli("click", tid, "--role", "treeitem", "--name", name)
            assert rc == 0, (name, got)
            assert value(jcli, tid, "window.LOG").pop() == expected, name


def test_tree_plain_nested_items_click_their_own_rows_not_a_checkbox(jcli, page):
    with page("/target_tree_plain.html") as tid:
        got, rc = jcli("click", tid, "--role", "treeitem", "--name", "Parent")
        assert rc == 0, got
        assert value(jcli, tid, "window.LOG") == ["p"]
        assert value(jcli, tid, "document.getElementById('pcheck').checked") is False
        for name, expected in [("Child One", "c1"), ("Grandchild", "g1"), ("Child Two", "c2")]:
            got, rc = jcli("click", tid, "--role", "treeitem", "--name", name)
            assert rc == 0, (name, got)
            assert value(jcli, tid, "window.LOG").pop() == expected, name


# --- selectors (B6) --------------------------------------------------------
def test_snapshot_selectors_are_valid_unique_and_cross_shadow_roots(jcli, page):
    with page("/target_selectors_hard.html") as tid:
        snap, rc = jcli("snapshot", tid)
        assert rc == 0, snap
        by_name = {e["name"]: e for e in snap["elements"]}
        assert {"Leading", "Dup A", "Dup B", "Deep", "Shadow field"} <= set(by_name), by_name
        assert by_name["Dup A"]["selector"] != by_name["Dup B"]["selector"]
        assert all(e["selector"].strip() != "#same" for e in snap["elements"])
        expected = {"Leading": "leading", "Dup A": "dupa", "Dup B": "dupb",
                    "Deep": "deep", "Shadow field": "in:field"}
        for name, hit in expected.items():
            value(jcli, tid, "window.HIT = ''")
            got, rc = jcli("click", tid, "--selector", by_name[name]["selector"],
                           "--timeout", "1500")
            assert rc == 0, (name, got)
            assert value(jcli, tid, "window.HIT") == hit, name

        deep_sel = by_name["Deep"]["selector"]
        assert ">>>" in deep_sel, deep_sel
        got, rc = jcli("wait", tid, "--selector", deep_sel, "--timeout", "3000")
        assert rc == 0, got

        field_sel = by_name["Shadow field"]["selector"]
        got, rc = jcli("fill", tid, "across", "--selector", field_sel)
        assert rc == 0, got
        got = value(jcli, tid, "document.getElementById('outer one').shadowRoot"
                               ".querySelector('x-inner').shadowRoot"
                               ".getElementById('in:field').value")
        assert got == "across"


# --- click/hover --at and screenshots --------------------------------------
def test_click_and_hover_at(jcli, page):
    with page("/target_at.html") as tid:
        got, rc = jcli("click", tid, "--at", "70,35")
        assert rc == 0 and got["matched"] == 1, got
        assert got["hit"] == {"tag": "button", "name": "Alpha"}, got
        assert value(jcli, tid, "document.getElementById('res').textContent") == "alpha"

        got, rc = jcli("click", tid, "--at", "250,140")
        assert rc == 0, got
        assert got["hit"] == {"tag": "div", "name": "Beta"}, got
        assert value(jcli, tid, "document.getElementById('res').textContent") == "beta"

        got, rc = jcli("click", tid, "--at", "100,325")
        assert rc == 0, got
        assert got["hit"] == {"tag": "button", "name": "Gamma"}, got
        assert value(jcli, tid, "document.getElementById('res').textContent") == "gamma"

        got, rc = jcli("hover", tid, "--at", "60,220")
        assert rc == 0, got
        assert got["hit"] == {"tag": "div", "name": "Hover me"}, got
        assert value(jcli, tid, "document.getElementById('hovres').textContent") == "hovered"

        value(jcli, tid, "document.getElementById('res').textContent = 'idle'")
        for bad in ("-1,10", "99999,10", "10,99999", "nope", "10"):
            got, rc = jcli("click", tid, "--at", bad)
            assert rc == 1 and got["error"]["kind"] == "bad-args", (bad, got)
        assert value(jcli, tid, "document.getElementById('res').textContent") == "idle"

        for extra in (["--selector", "#b"], ["--text", "Beta"], ["--exact"]):
            got, rc = jcli("click", tid, "--at", "70,35", *extra)
            assert rc == 1 and got["error"]["kind"] == "bad-args", (extra, got)
        got, rc = jcli("hover", tid, "--at", "70,35", "--role", "button", "--name", "Alpha")
        assert rc == 1 and got["error"]["kind"] == "bad-args", got

        got, rc = jcli("run", "--target", tid,
                       "--step", "click --at 70,35",
                       "--step", "eval \"document.getElementById('res').textContent\"")
        assert rc == 0, got
        assert got["results"][0]["result"]["hit"]["name"] == "Alpha", got
        assert got["results"][1]["result"] == "alpha", got


@pytest.mark.usefixtures("needs_chrome")
def test_default_screenshot_pixels_match_at_on_dpr2(manage, state_env, server, tmp_path):
    port, name = free_port(), f"pytest-dpr2-{free_port()}"
    p = manage("start", "--name", name, "--port", port, "--ephemeral",
               f"--chrome-arg={MOCK_KEYCHAIN}", "--", "--force-device-scale-factor=2")
    assert p.returncode == 0, p.stdout + p.stderr

    def run(*args, timeout=90):
        cp = subprocess.run([sys.executable, "-m", "chromectl", "--port", str(port),
                             *map(str, args), "--json"],
                            capture_output=True, text=True, timeout=timeout, env=state_env)
        try:
            return json.loads(cp.stdout), cp.returncode
        except json.JSONDecodeError:
            raise AssertionError(f"unparseable: {cp.stdout!r} {cp.stderr!r}")

    try:
        got, rc = run("open", f"{server}/target_at.html")
        assert rc == 0, got
        tid = got["id"]
        dpr, rc = run("eval", tid, "window.devicePixelRatio")
        assert rc == 0 and dpr == 2, dpr
        css, rc = run("eval", tid, "[window.innerWidth, window.innerHeight]")
        out = tmp_path / "dpr2.png"
        got, rc = run("screenshot", tid, "--out", out)
        assert rc == 0, got
        assert png_size(out) == tuple(css), (png_size(out), css)

        got, rc = run("click", tid, "--at", "70,35")
        assert rc == 0 and got["hit"]["name"] == "Alpha", got
        assert run("eval", tid, "document.getElementById('res').textContent")[0] == "alpha"
        run("close", tid)
    finally:
        manage("stop", name, "--purge", "--force")


# --- review findings -------------------------------------------------------
def test_wait_text_is_not_satisfied_by_hidden_text_in_a_visible_parent(jcli, page):
    with page("/empty.html") as tid:
        jcli("eval", tid, "document.body.innerHTML = '<div>shown <span hidden>Payment done</span></div>'")
        got, rc = jcli("wait", tid, "--text", "Payment done", "--timeout", "600")
        assert rc == 1 and got["error"]["kind"] == "timeout", got


def test_fill_by_ref_stays_with_an_element_whose_text_is_its_value(jcli, page):
    with page("/empty.html") as tid:
        jcli("eval", tid, "document.body.innerHTML = '<div id=ed contenteditable tabindex=0 "
                          "style=\"cursor:pointer\" onclick=\"1\">old words</div>'")
        snap, _ = jcli("snapshot", tid)
        ref = next(e["ref"] for e in snap["elements"] if "old words" in e["name"] or e["selector"] == "#ed")
        got, rc = jcli("fill", tid, "new words", "--ref", ref, "--enter")
        assert rc == 0 and got["verified"] is True and got["matched"] == 1, got


def test_type_selector_crosses_shadow_roots_with_the_same_syntax_as_click(jcli, page):
    with page("/empty.html") as tid:
        jcli("eval", tid, "const h = document.createElement('div'); h.id = 'h'; document.body.append(h);"
                          "h.attachShadow({mode: 'open'}).innerHTML = '<input id=i>'; 1")
        got, rc = jcli("type", tid, "abc", "--selector", "#h >>> #i")
        assert rc == 0, got
        assert value(jcli, tid, "document.getElementById('h').shadowRoot.getElementById('i').value") == "abc"


def test_snapshot_of_a_very_long_list_stays_fast(jcli, page):
    with page("/empty.html") as tid:
        jcli("eval", tid, "document.body.innerHTML = '<div>' + '<button>b</button>'.repeat(12000) + '</div>'; 1")
        t0 = time.time()
        snap, rc = jcli("snapshot", tid, "--max", "3")
        assert rc == 0 and snap["total"] == 12000, snap
        assert snap["elements"][1]["selector"].endswith("button:nth-of-type(2)")
        assert time.time() - t0 < 15


def test_a_submit_input_is_found_and_named_by_its_value(jcli, page):
    with page("/empty.html") as tid:
        jcli("eval", tid, "document.body.innerHTML = '<input type=submit value=\"Log in\" onclick=\"window.hit = 1\">'")
        got, rc = jcli("click", tid, "--text", "Log in")
        assert rc == 0 and got["hit"] == {"tag": "input", "name": "Log in"}, got
        assert value(jcli, tid, "window.hit") == 1


def test_a_modal_in_the_way_is_named(jcli, page):
    with page("/empty.html") as tid:
        jcli("eval", tid, "document.body.innerHTML = '<input id=q><button id=b>under</button>"
                          "<dialog id=m style=\"width:90vw;height:90vh\"><a href=#>Promo link</a></dialog>';"
                          "document.getElementById('m').showModal(); 1")
        got, rc = jcli("click", tid, "--selector", "#b", "--timeout", "800")
        assert rc == 1 and "obscured by <dialog#m>" in got["error"]["message"], got
        got, rc = jcli("fill", tid, "x", "--selector", "#q", "--timeout", "800")
        assert rc == 1 and 'a "Promo link" has it' in got["error"]["message"], got


def test_a_click_never_lands_on_what_slides_over_its_target(jcli, page):
    """The mover covers the button only after the mouse has arrived, so the hit test before
    the press cannot see it. The press must be held back and tried again."""
    with page("/empty.html") as tid:
        jcli("eval", tid, """document.body.innerHTML = `
          <button id=t style="position:absolute;left:50px;top:50px;width:100px;height:40px">Target</button>
          <button id=m style="position:absolute;left:400px;top:50px;width:100px;height:40px">Mover</button>`;
          window.log = []; const $ = id => document.getElementById(id);
          for (const e of ['pointerdown', 'mousedown', 'mouseup', 'click', 'focus'])
            for (const id of ['t', 'm']) $(id).addEventListener(e, () => log.push(id + ':' + e));
          $('t').addEventListener('mousemove', () => {
            $('m').style.left = '50px'; setTimeout(() => { $('m').style.left = '400px'; }, 400); }, {once: true}); 1""")
        got, rc = jcli("click", tid, "--selector", "#t")
        assert rc == 0, got
        log = value(jcli, tid, "log")
        assert "t:click" in log and not [e for e in log if e.startswith("m:")], log


def test_a_click_on_a_target_that_stays_covered_fails_and_names_the_cover(jcli, page):
    with page("/empty.html") as tid:
        jcli("eval", tid, """document.body.innerHTML = `<button id=t style="width:100px;height:40px">Target</button>
          <div id=veil hidden style="position:fixed;inset:0"></div>`; window.clicks = 0;
          const v = document.getElementById('veil'); v.onclick = () => clicks++;
          document.getElementById('t').addEventListener('mousemove', () => { v.hidden = false; }); 1""")
        got, rc = jcli("click", tid, "--selector", "#t", "--timeout", "1500")
        assert rc == 1 and got["error"]["kind"] == "timeout" and "div#veil" in got["error"]["message"], got
        assert value(jcli, tid, "clicks") == 0
        # and our guard is gone: the page takes clicks again
        assert jcli("click", tid, "--at", "20,20")[1] == 0
        assert value(jcli, tid, "clicks") == 1
