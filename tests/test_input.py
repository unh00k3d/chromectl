"""Input lane: fill read-back (A1, A2, A9), type focus (A3), press combinations.

Fixtures are the `input_*.html` pages in tests/fixtures; the existing A1/A2/A3
repros stay in tests/test_gaps.py.
"""
import json
import sys

import pytest

MAC = sys.platform == "darwin"
PRIMARY = 4 if MAC else 2          # modifier bit for Mod: Meta on macOS, Ctrl elsewhere
SHIFT = 8
CTRL = 2


def eval_js(jcli, tid, expr):
    got, rc = jcli("eval", tid, expr)
    assert rc == 0, got
    return got


@pytest.mark.parametrize("sel,val", [
    ("#d", "2026-12-27"),
    ("#t", "13:45"),
    ("#dt", "2026-12-27T13:45"),
    ("#mo", "2026-12"),
    ("#wk", "2026-W52"),
    ("#rg", "73"),
    ("#co", "#ff8800"),
])
def test_fill_sets_picker_inputs_through_the_native_setter(jcli, page, sel, val):
    with page("/input_fields.html") as tid:
        got, rc = jcli("fill", tid, val, "--selector", sel)
        assert rc == 0 and got["ok"] is True, got
        assert got["actual"] == val, got
        assert eval_js(jcli, tid, f"document.querySelector({sel!r}).value") == val


def test_fill_invalid_date_is_a_mismatch(jcli, page):
    with page("/input_fields.html") as tid:
        got, rc = jcli("fill", tid, "not-a-date", "--selector", "#d")
        assert rc == 1 and got["ok"] is False, got
        assert got["error"]["kind"] == "mismatch"
        assert got["expected"] == "not-a-date" and got["actual"] == "", got


def test_fill_number_given_letters_is_a_mismatch(jcli, page):
    with page("/input_fields.html") as tid:
        got, rc = jcli("fill", tid, "abc", "--selector", "#num")
        assert rc == 1 and got["error"]["kind"] == "mismatch", got
        assert got["expected"] == "abc" and got["actual"] == "", got
        got, rc = jcli("fill", tid, "42", "--selector", "#num")
        assert rc == 0 and got["actual"] == "42", got


def test_fill_reports_maxlength_and_masked_input_as_they_really_are(jcli, page):
    with page("/input_fields.html") as tid:
        got, rc = jcli("fill", tid, "12345", "--selector", "#m")
        assert rc == 1 and got["error"]["kind"] == "mismatch", got
        assert got["expected"] == "12345" and got["actual"] == "123"
        assert "12345" in got["error"]["message"] and "123" in got["error"]["message"]
        got, rc = jcli("fill", tid, "12ab34", "--selector", "#mask")
        assert rc == 1 and got["error"]["kind"] == "mismatch", got
        assert got["actual"] == "1234"


def test_fill_password_mismatch_never_prints_the_values(jcli, page, cli):
    with page("/input_fields.html") as tid:
        got, rc = jcli("fill", tid, "secret", "--selector", "#pw4")
        assert rc == 1 and got["error"]["kind"] == "mismatch", got
        assert got["expected"] == "secret" and got["actual"] == "secr"
        p = cli("fill", tid, "secret", "--selector", "#pw4")
        assert p.returncode == 1
        out = p.stdout + p.stderr
        assert "secret" not in out and "secr" not in out
        assert "6" in out and "4" in out
        p = cli("fill", tid, "abcd", "--selector", "#pw4")
        assert p.returncode == 0
        assert "abcd" not in (p.stdout + p.stderr)
        assert "4" in p.stdout


def test_fill_waits_for_a_framework_that_settles_late(jcli, page):
    with page("/input_fields.html") as tid:
        got, rc = jcli("fill", tid, "hello", "--selector", "#defer")
        assert rc == 0 and got["ok"] is True, got
        assert got["actual"] == "hello" and got.get("verified") is True


def test_fill_reports_a_late_reformat_after_it_settles(jcli, page):
    with page("/input_fields.html") as tid:
        got, rc = jcli("fill", tid, "hi", "--selector", "#late")
        assert rc == 1 and got["error"]["kind"] == "mismatch", got
        assert got["expected"] == "hi" and got["actual"] == "hi!", got


def test_fill_empty_clears_the_field(jcli, page):
    with page("/input_fields.html") as tid:
        got, rc = jcli("fill", tid, "", "--selector", "#txt")
        assert rc == 0 and got["ok"] and got["actual"] == "", got
        assert eval_js(jcli, tid, "document.getElementById('txt').value") == ""


def test_fill_enter_submits_the_form(jcli, page):
    with page("/input_fields.html") as tid:
        got, rc = jcli("fill", tid, "ada", "--selector", "#q", "--enter")
        assert rc == 0 and got["ok"], got
        assert eval_js(jcli, tid, "!!window.__submitted") is True


def test_fill_finds_a_replaced_element_through_the_locator(jcli, page):
    with page("/input_fields.html") as tid:
        got, rc = jcli("fill", tid, "hello", "--selector", "#swap")
        assert rc == 0 and got["ok"] is True, got
        assert got["actual"] == "hello" and got.get("verified") is True
        assert eval_js(jcli, tid, "document.getElementById('swap').value") == "hello"
        got, rc = jcli("fill", tid, "hello", "--selector", "#swapbad")
        assert rc == 1 and got["error"]["kind"] == "mismatch", got
        assert got["actual"] == "hello!" and got["expected"] == "hello"


def test_fill_says_unverified_when_the_element_cannot_be_read(jcli, page):
    with page("/input_fields.html") as tid:
        got, rc = jcli("fill", tid, "hello", "--selector", "#gone")
        assert rc == 0 and got["ok"] is True, got
        assert got.get("verified") is False


def test_fill_textarea_contenteditable_and_shadow_input(jcli, page):
    with page("/input_fields.html") as tid:
        got, rc = jcli("fill", tid, "one\ntwo", "--selector", "#ta")
        assert rc == 0 and got["ok"] and got["actual"] == "one\ntwo", got
        assert eval_js(jcli, tid, "document.getElementById('ta').value") == "one\ntwo"

        # CRLF in the request is not a mismatch against a textarea holding LF
        got, rc = jcli("fill", tid, "a\r\nb", "--selector", "#ta")
        assert rc == 0 and got["ok"] and got["actual"] == "a\nb", got

        got, rc = jcli("fill", tid, "hello world", "--selector", "#ce")
        assert rc == 0 and got["ok"] and got["actual"] == "hello world", got

        got, rc = jcli("fill", tid, "hello world", "--selector", "#cezw")
        assert rc == 0 and got["ok"] and got["actual"] == "hello world", got

        got, rc = jcli("fill", tid, "in shadow", "--selector", "#inner")
        assert rc == 0 and got["ok"] and got["actual"] == "in shadow", got
        assert eval_js(jcli, tid,
                       "document.getElementById('host').shadowRoot.getElementById('inner').value"
                       ) == "in shadow"


def test_fill_select_compares_the_chosen_option(jcli, page):
    with page("/input_fields.html") as tid:
        got, rc = jcli("fill", tid, "Beta", "--selector", "#sel")
        assert rc == 0 and got["ok"] is True, got
        assert got["actual"] == "b"
        assert eval_js(jcli, tid, "document.getElementById('sel').value") == "b"


def test_fill_focus_trap_reports_a_mismatch_and_writes_nothing(jcli, page):
    with page("/input_focus.html") as tid:
        got, rc = jcli("fill", tid, "Ada", "--selector", "#name")
        assert rc == 1 and got["error"]["kind"] == "mismatch", got
        assert "email" in got["error"]["message"]
        assert eval_js(jcli, tid, "document.getElementById('email').value") == ""


def test_type_fails_when_selector_cannot_take_focus(jcli, page):
    with page("/input_fields.html") as tid:
        got, rc = jcli("fill", tid, "4111", "--selector", "#q")
        assert rc == 0, got
        got, rc = jcli("type", tid, "SECRET", "--selector", "#host")
        assert rc == 1 and got["error"]["kind"] == "bad-args", got
        assert eval_js(jcli, tid, "document.getElementById('q').value") == "4111"


def test_type_needs_an_editable_focus_and_names_it(jcli, page):
    with page("/input_fields.html") as tid:
        got, rc = jcli("type", tid, "x")
        assert rc == 1 and got["error"]["kind"] == "bad-args", got
        got, rc = jcli("type", tid, "hello", "--selector", "#q")
        assert rc == 0 and got["ok"] is True, got
        assert got["focused"] == "input#q"
        assert eval_js(jcli, tid, "document.getElementById('q').value") == "hello"


def test_type_into_an_editable_inside_an_open_shadow_root(jcli, page):
    with page("/input_fields.html") as tid:
        got, rc = jcli("type", tid, "shadow", "--selector", "#inner")
        assert rc == 0 and got["ok"] is True, got
        assert got["focused"] == "input#inner"
        assert eval_js(jcli, tid,
                       "document.getElementById('host').shadowRoot.getElementById('inner').value"
                       ) == "shadow"


def test_type_enter_submits_the_form(jcli, page):
    with page("/input_fields.html") as tid:
        got, rc = jcli("type", tid, "ada", "--selector", "#q", "--enter")
        assert rc == 0 and got["ok"] and got["focused"] == "input#q", got
        assert eval_js(jcli, tid, "!!window.__submitted") is True


def test_press_sends_codes_and_modifiers(jcli, page):
    with page("/input_keys.html") as tid:
        got, rc = jcli("press", tid, "a", "A", "+", "?", "1", "Insert", "F2", "F12",
                       "Space", "Mod+K", "Ctrl+Shift+P")
        assert rc == 0 and got["ok"] is True, got
        keys = eval_js(jcli, tid,
                       "__keys.filter(k => k.type === 'keydown')"
                       ".map(k => [k.key, k.code, k.keyCode, k.modifiers])")
        assert keys == [
            ["a", "KeyA", 65, 0],
            ["A", "KeyA", 65, SHIFT],
            ["+", "Equal", 187, SHIFT],
            ["?", "Slash", 191, SHIFT],
            ["1", "Digit1", 49, 0],
            ["Insert", "Insert", 45, 0],
            ["F2", "F2", 113, 0],
            ["F12", "F12", 123, 0],
            [" ", "Space", 32, 0],
            ["k", "KeyK", 75, PRIMARY],
            ["P", "KeyP", 80, CTRL | SHIFT],
        ], keys


def test_press_shift_tab_moves_the_focus_back(jcli, page):
    with page("/input_keys.html") as tid:
        got, rc = jcli("press", tid, "Shift+Tab", "--selector", "#second")
        assert rc == 0, got
        assert eval_js(jcli, tid, "document.activeElement.id") == "first"


def test_press_space_toggles_a_checkbox(jcli, page):
    with page("/input_keys.html") as tid:
        got, rc = jcli("press", tid, "Space", "--selector", "#c")
        assert rc == 0, got
        assert eval_js(jcli, tid, "document.getElementById('c').checked") is True


def test_press_unknown_key_is_bad_args_and_lists_valid_names(jcli, page):
    with page("/input_keys.html") as tid:
        got, rc = jcli("press", tid, "NopeKey")
        assert rc == 1 and got["error"]["kind"] == "bad-args", got
        msg = got["error"]["message"]
        assert "F1" in msg and "Enter" in msg and "Mod" in msg


def test_a9_fill_replaces_the_whole_editor_document(jcli, page):
    with page("/input_monaco_like.html") as tid:
        before = eval_js(jcli, tid, "window.__model()")
        assert before.count("\n") == 119
        got, rc = jcli("fill", tid, "REPLACED", "--selector", "#input")
        assert rc == 0 and got["ok"] is True, got
        assert eval_js(jcli, tid, "window.__model()") == "REPLACED"
        assert got.get("verified") is False


def test_fill_form_reports_mismatch_extras_and_does_not_submit(jcli, page):
    with page("/input_fields.html") as tid:
        got, rc = jcli("fill-form", tid, "--set", "#q=ok", "--set", "#m=abc")
        assert rc == 0 and got["ok"] is True, got
        assert [f.get("actual") for f in got["fields"]] == ["ok", "abc"], got

        got, rc = jcli("fill-form", tid, "--set", "#m=12345", "--submit", "#sub")
        assert rc == 1 and got["ok"] is False, got
        assert got["error"]["kind"] == "mismatch"
        assert got["expected"] == "12345" and got["actual"] == "123", got
        assert got["submitted"] is False
        assert got["fields"][0]["ok"] is False
        assert got["fields"][0]["actual"] == "123"
        assert eval_js(jcli, tid, "!!window.__submitted") is False


def test_run_fill_reports_actual_and_mismatch(jcli, server):
    got, rc = jcli("run",
                   "--step", f"open {server}/input_fields.html",
                   "--step", "fill 2026-12-27 --selector #d",
                   "--step", "fill 12345 --selector #m",
                   timeout=120)
    assert rc == 1 and got["ok"] is False and got["failed"] == 1, got
    r = got["results"]
    assert r[1]["ok"] is True and r[1]["result"]["actual"] == "2026-12-27", r[1]
    assert r[2]["ok"] is False and r[2]["error"]["kind"] == "mismatch", r[2]
    assert r[2]["actual"] == "123" and r[2]["expected"] == "12345", r[2]


def test_run_a9_fill_and_verified_false(jcli, server):
    got, rc = jcli("run",
                   "--step", f"open {server}/input_monaco_like.html",
                   "--step", "fill REPLACED --selector #input",
                   "--step", "eval window.__model()",
                   timeout=120)
    assert rc == 0 and got["ok"] is True, got
    r = got["results"]
    assert r[1]["result"]["ok"] is True and r[1]["result"]["verified"] is False, r[1]
    assert r[2]["result"] == "REPLACED", r[2]


def test_run_type_and_press(jcli, server):
    got, rc = jcli("run",
                   "--step", f"open {server}/input_keys.html",
                   "--step", "type hello --selector #i",
                   "--step", "press F2 --selector #i",
                   "--step", "press Shift+Tab --selector #second",
                   "--step", "eval document.activeElement.id",
                   "--step", "eval window.__keys.filter(k => k.keyCode === 113).length",
                   "--step", "eval document.getElementById(String.fromCharCode(105)).value",
                   timeout=120)
    assert rc == 0 and got["ok"] is True, got
    r = got["results"]
    assert r[1]["result"]["focused"] == "input#i", r[1]
    assert r[4]["result"] == "first", r[4]
    assert r[5]["result"] == 2, r[5]
    assert r[6]["result"] == "hello", r[6]


def test_run_fill_form_mismatch_extras(jcli, server):
    got, rc = jcli("run",
                   "--step", f"open {server}/input_fields.html",
                   "--step", "fill-form --set #m=12345 --submit #sub",
                   timeout=120)
    assert rc == 1 and got["failed"] == 1, got
    r = got["results"][1]
    assert r["ok"] is False and r["error"]["kind"] == "mismatch", r
    assert r["expected"] == "12345" and r["actual"] == "123", r


# --- found in review --------------------------------------------------------
def _inject(jcli, tid, html, script="1"):
    eval_js(jcli, tid, f"document.body.innerHTML = {json.dumps(html)}; {script}; 1")


def test_fill_of_a_code_field_that_moves_on_is_not_a_mismatch(jcli, page):
    """One box per digit: the page moves the focus itself, after taking the value."""
    with page("/index.html") as tid:
        _inject(jcli, tid, "<input id=a maxlength=1><input id=b maxlength=1>",
                "document.getElementById('a').addEventListener('input', () => document.getElementById('b').focus())")
        got, rc = jcli("fill", tid, "7", "--selector", "#a")
        assert rc == 0 and got["actual"] == "7" and got["verified"] is True, got
        assert eval_js(jcli, tid, "[a.value, b.value, document.activeElement.id]") == ["7", "", "b"]


def test_fill_sends_no_shortcut_to_an_ordinary_field(jcli, page):
    """A page may have its own Cmd+A. Only an editor that hides its textarea needs the key."""
    with page("/index.html") as tid:
        _inject(jcli, tid, "<input id=a value=old><textarea id=t>old</textarea><div id=c contenteditable>old</div>",
                "window.KEYS = []; addEventListener('keydown', e => KEYS.push(e.key), true)")
        for sel in ("#a", "#t", "#c"):
            got, rc = jcli("fill", tid, "new", "--selector", sel)
            assert rc == 0 and got["actual"] == "new", got
        assert eval_js(jcli, tid, "KEYS") == []


def test_press_shift_enter_breaks_the_line_and_shift_space_types(jcli, page):
    with page("/index.html") as tid:
        _inject(jcli, tid, "<textarea id=t></textarea>")
        got, rc = jcli("press", tid, "a", "Shift+Enter", "b", "Shift+Space", "c", "--selector", "#t")
        assert rc == 0, got
        assert eval_js(jcli, tid, "t.value") == "a\nb c"


def test_press_shift_with_punctuation_gives_the_shifted_character(jcli, page):
    with page("/index.html") as tid:
        _inject(jcli, tid, "<input id=a>")
        got, rc = jcli("press", tid, "Shift+-", "Shift+/", "Shift+1", "Shift+x", "--selector", "#a")
        assert rc == 0, got
        assert eval_js(jcli, tid, "a.value") == "_?!X"
