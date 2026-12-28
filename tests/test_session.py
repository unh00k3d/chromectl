"""Session core: dialogs (C2), popups (C5) and command deadlines (F7).

Dialogs and tabs are exercised one-shot, inside `run` (a pooled connection) and through
the daemon, because the three differ in how long a connection lives and how events are
buffered between commands.
"""
import contextlib
import json
import subprocess
import sys
import time

import pytest

from chromectl import session

from .conftest import free_port


def value(jcli, tid, expr):
    got, rc = jcli("eval", tid, expr)
    assert rc == 0, got
    return got


def _pages(jcli):
    return {t["id"] for t in jcli("list")[0] if t["type"] == "page"}


def _dialog(got):
    assert got.get("dialog"), got
    return got["dialog"][0]


def wedge(tid, jcli):
    """Open a dialog without any connection having Page enabled: the tab is now stuck."""
    import websocket
    t = next(t for t in jcli("list")[0] if t["id"] == tid)
    url = t["webSocketDebuggerUrl"]
    ws = websocket.create_connection(url, max_size=None, enable_multithread=True,
                                     suppress_origin=True, socket=session._ws_socket(url, 30))
    try:
        ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                            "params": {"expression": "setTimeout(() => alert(1), 50)"}}))
        ws.recv()
    finally:
        ws.close()
    time.sleep(0.35)


@pytest.fixture
def dialogs(page):
    with page("/session_dialogs.html") as tid:
        yield tid


@pytest.fixture
def spawn(chrome, state_env):
    """Start a background chromectl command against the test browser."""
    procs = []

    def run(*args):
        p = subprocess.Popen([sys.executable, "-m", "chromectl", "--port", str(chrome),
                              *[str(x) for x in args]],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             env=state_env)
        procs.append(p)
        return p

    yield run
    for p in procs:
        if p.poll() is None:
            p.kill()
            p.communicate()


@contextlib.contextmanager
def daemon_cx(chrome, state_env, short_tmp):
    """A `--port chrome` CLI function in an environment whose HOME holds the daemon socket."""
    env = dict(state_env, HOME=str(short_tmp))

    def cx(*args):
        return subprocess.run([sys.executable, "-m", "chromectl", "--port", str(chrome),
                               *[str(x) for x in args]],
                              capture_output=True, text=True, timeout=60, env=env)

    assert cx("daemon", "start").returncode == 0
    try:
        yield cx
    finally:
        cx("daemon", "stop")


# --- C2: dialogs --------------------------------------------------------------------
def test_c2_alert_is_answered_and_reported(jcli, dialogs):
    got, rc = jcli("click", dialogs, "--selector", "#alert")
    assert rc == 0, got
    d = _dialog(got)
    assert d["type"] == "alert" and d["message"] == "hello"
    assert d["action"] == "dismissed" and d["by"] == "policy"
    assert jcli("eval", dialogs, "1 + 1") == (2, 0)


def test_c2_no_dialog_key_when_there_was_none(jcli, dialogs):
    got, rc = jcli("click", dialogs, "--selector", "#plain")
    assert rc == 0 and "dialog" not in got and "opened" not in got, got


@pytest.mark.parametrize("policy,title,action", [
    ("accept", "yes", "accepted"), ("dismiss", "no", "dismissed")])
def test_c2_dialog_policy_is_applied_at_once(jcli, dialogs, policy, title, action):
    got, rc = jcli("click", dialogs, "--selector", "#confirm", "--on-dialog", policy)
    assert rc == 0, got
    d = _dialog(got)
    assert d["action"] == action and d["by"] == "policy"
    assert value(jcli, dialogs, "document.title") == title


def test_c2_default_dismisses_a_confirm(jcli, dialogs):
    got, rc = jcli("click", dialogs, "--selector", "#confirm")
    assert rc == 0 and _dialog(got)["action"] == "dismissed", got
    assert value(jcli, dialogs, "document.title") == "no"


def test_c2_prompt_text_is_typed_with_an_explicit_policy(jcli, dialogs):
    got, rc = jcli("click", dialogs, "--selector", "#prompt",
                   "--on-dialog", "accept", "--dialog-text", "Ada")
    assert rc == 0, got
    d = _dialog(got)
    assert d["action"] == "accepted" and d["text"] == "Ada", d
    assert value(jcli, dialogs, "document.getElementById('out').value") == "Ada"


def test_c2_eval_answers_a_dialog_and_notes_it_on_stderr(cli, jcli, dialogs):
    p = cli("eval", dialogs, "alert('x'); 42", "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    assert json.loads(p.stdout) == 42
    assert "dialog" in p.stderr and "x" in p.stderr
    assert jcli("eval", dialogs, "1 + 1") == (2, 0)


def test_c2_eval_takes_dialog_options(jcli, dialogs):
    got, rc = jcli("eval", dialogs, "prompt('p?')",
                   "--on-dialog", "accept", "--dialog-text", "Eve")
    assert rc == 0 and got == "Eve", got


def test_c2_a_dialog_command_answers_first_and_its_text_reaches_the_page(jcli, dialogs, spawn):
    proc = spawn("dialog", dialogs, "--accept", "--text", "Ada", "--max", "8", "--json")
    time.sleep(1.5)
    assert proc.poll() is None, proc.communicate()
    got, rc = jcli("click", dialogs, "--selector", "#prompt", timeout=20)
    assert rc == 0, got
    assert value(jcli, dialogs, "document.getElementById('out').value") == "Ada"
    d = _dialog(got)
    assert d["action"] == "accepted" and d["by"] == "other" and d["text"] == "Ada", d


def test_c2_the_dialog_command_sees_and_reports_every_dialog(jcli, dialogs, spawn):
    proc = spawn("dialog", dialogs, "--accept", "--text", "Zoe", "--max", "4", "--json")
    time.sleep(1.5)
    assert proc.poll() is None, proc.communicate()
    assert jcli("eval", dialogs, "setTimeout(() => { window.__r = prompt('p?') }, 50)")[1] == 0
    time.sleep(0.5)
    assert value(jcli, dialogs, "window.__r") == "Zoe"
    out, err = proc.communicate(timeout=10)
    assert proc.returncode == 0, out + err
    report = json.loads(out)
    assert report["count"] == 1, report
    d = report["dialogs"][0]
    assert d["type"] == "prompt" and d["action"] == "accepted", d


def test_c2_other_acting_commands_report_dialogs(jcli, dialogs):
    cases = [
        ("press", dialogs, "Enter", "--selector", "#key"),
        ("type", dialogs, "z", "--selector", "#ty"),
        ("fill", dialogs, "hi", "--selector", "#fill"),
        ("hover", dialogs, "--selector", "#hov"),
        ("fill-form", dialogs, "--set", "#fill=hi"),
    ]
    for args in cases:
        got, rc = jcli(*args, "--on-dialog", "accept")
        assert rc == 0, (args, got)
        assert _dialog(got)["action"] == "accepted", (args, got)


def test_c2_expand_reports_the_dialog_its_click_opened(jcli, page):
    with page("/session_tree.html") as tid:
        got, rc = jcli("expand", tid, "--path", "Branch", "--on-dialog", "accept")
        assert rc == 0 and _dialog(got)["message"] == "tree", got


def test_c2_goto_and_reload_report_an_onload_dialog(jcli, dialogs, server):
    got, rc = jcli("goto", dialogs, server + "/session_alert_onload.html",
                   "--on-dialog", "accept")
    assert rc == 0 and got["loaded"] is True, got
    assert _dialog(got)["message"] == "loaded" and _dialog(got)["action"] == "accepted"
    got, rc = jcli("reload", dialogs, "--on-dialog", "accept")
    assert rc == 0 and got["loaded"] is True, got
    assert _dialog(got)["message"] == "loaded"


def test_c2_default_accepts_beforeunload(jcli, page):
    with page("/session_beforeunload.html") as tid:
        got, rc = jcli("click", tid, "--selector", "#bye")
        assert rc == 0, got
        d = _dialog(got)
        assert d["type"] == "beforeunload" and d["action"] == "accepted", d
        assert value(jcli, tid, "location.pathname").endswith("session_popup.html")


def test_c2_human_output_prints_a_dialog_line(cli, dialogs):
    p = cli("click", dialogs, "--selector", "#alert")
    assert p.returncode == 0 and "dialog" in p.stdout and "hello" in p.stdout, p.stdout


# --- C2: wedged tabs ----------------------------------------------------------------
def test_c2_other_commands_fail_fast_and_name_the_way_out(jcli, dialogs):
    wedge(dialogs, jcli)
    started = time.time()
    got, rc = jcli("eval", dialogs, "1 + 1", timeout=20)
    assert rc == 1 and got["error"]["kind"] == "timeout", got
    assert time.time() - started < 14, "a wedged tab must not wait for the 30 s CDP timeout"
    msg = got["error"]["message"]
    assert "goto" in msg and "reload" in msg, msg
    started = time.time()
    got, rc = jcli("click", dialogs, "--selector", "#plain", "--timeout", "2s", timeout=20)
    assert rc == 1 and got["error"]["kind"] == "timeout", got
    assert time.time() - started < 5


def test_c2_goto_recovers_a_wedged_tab(jcli, dialogs, server):
    wedge(dialogs, jcli)
    got, rc = jcli("goto", dialogs, server + "/session_popup.html", "--timeout", "5")
    assert rc == 0 and got["loaded"] is True, got
    assert value(jcli, dialogs, "location.pathname").endswith("session_popup.html")
    assert jcli("eval", dialogs, "1 + 1") == (2, 0)


def test_c2_reload_recovers_a_wedged_tab(jcli, dialogs):
    wedge(dialogs, jcli)
    got, rc = jcli("reload", dialogs, "--timeout", "5")
    assert rc == 0 and got["loaded"] is True, got
    assert jcli("eval", dialogs, "1 + 1") == (2, 0)


# --- C5: opened tabs and navigation -------------------------------------------------
def test_c5_click_reports_the_tab_it_opened(jcli, cli, dialogs):
    before = _pages(jcli)
    got, rc = jcli("click", dialogs, "--selector", "#popup")
    assert rc == 0, got
    new = _pages(jcli) - before
    assert new, "the popup should be listed once the click returns"
    assert got["navigated"] is False
    o = got["opened"][0]
    assert o["id"] in new and "session_popup.html" in o["url"], o
    assert got["navigated"] is False
    for tid in new:
        cli("close", tid)


def test_c5_click_reports_navigation_but_not_an_old_popup(jcli, dialogs):
    got, rc = jcli("click", dialogs, "--selector", "#same")
    assert rc == 0 and got["navigated"] is True and "opened" not in got, got
    got, rc = jcli("click", dialogs, "--selector", "#nav")
    assert rc == 0 and got["navigated"] is True and "opened" not in got, got


def test_c5_a_plain_click_does_not_wait_for_a_popup(jcli, dialogs):
    started = time.time()
    got, rc = jcli("click", dialogs, "--selector", "#plain")
    assert rc == 0 and got["navigated"] is False and "opened" not in got, got
    assert time.time() - started < 2.5


def test_c5_a_popup_from_before_the_command_is_not_reported(jcli, cli, dialogs):
    got, rc = jcli("click", dialogs, "--selector", "#popup")
    assert rc == 0, got
    popup = got["opened"][0]["id"]
    try:
        assert popup in _pages(jcli)
        got, rc = jcli("click", dialogs, "--selector", "#plain")
        assert rc == 0 and "opened" not in got, got
    finally:
        cli("close", popup)


def test_c5_human_output_prints_an_opened_line(cli, jcli, dialogs):
    got, rc = jcli("click", dialogs, "--selector", "#popup")
    assert rc == 0, got
    try:
        p = cli("click", dialogs, "--selector", "#plain")
        assert p.returncode == 0 and "opened" not in p.stdout
        p = cli("click", dialogs, "--selector", "#popup")
        assert p.returncode == 0 and "opened" in p.stdout, p.stdout
    finally:
        for tid in _pages(jcli):
            if tid != dialogs:
                cli("close", tid)


# --- C2/C5 inside `run` -------------------------------------------------------------
def test_run_reports_a_dialog_that_appeared_between_steps(jcli, page):
    with page("/session_dialogs.html") as tid:
        got, rc = jcli("run", "--target", tid,
                       "--step", "eval setTimeout(() => alert(`late`), 100); "
                                 "setTimeout(() => document.body.insertAdjacentHTML(`beforeend`, "
                                 "`<div id=late>x</div>`), 700)",
                       "--step", "wait --selector #late --timeout 5s",
                       "--step", "click --selector #alert")
        assert rc == 0, got
        res = [r["result"] for r in got["results"]]
        messages = [d["message"] for d in res[2]["dialog"]]
        assert "late" in messages and "hello" in messages, messages


def test_run_reports_a_tab_that_appeared_between_steps(jcli, cli, page):
    with page("/session_dialogs.html") as tid:
        got, rc = jcli("run", "--target", tid, "--step",
                       "eval setTimeout(() => window.open(new URL(`session_popup.html`, "
                       "location.href).href), 100); "
                       "setTimeout(() => document.body.insertAdjacentHTML(`beforeend`, "
                       "`<div id=late2>x</div>`), 700)",
                       "--step", "wait --selector #late2 --timeout 5s",
                       "--step", "click --selector #plain")
        assert rc == 0, got
        click = got["results"][2]["result"]
        assert click.get("opened"), click
        new = click["opened"][0]["id"]
        assert new in _pages(jcli)
        cli("close", new)


def test_run_dialog_options_are_defaults_and_a_step_wins(jcli, page):
    with page("/session_dialogs.html") as tid:
        got, rc = jcli("run", "--target", tid,
                       "--on-dialog", "accept", "--dialog-text", "Bob",
                       "--step", "click --selector #prompt",
                       "--step", "eval document.getElementById(`out`).value",
                       "--step", "click --selector #prompt --on-dialog dismiss",
                       "--step", "eval document.getElementById(`out`).value")
        assert rc == 0, got
        res = [r["result"] for r in got["results"]]
        d = res[0]["dialog"][0]
        assert d["action"] == "accepted" and d["text"] == "Bob", d
        assert res[1] == "Bob"
        assert res[2]["dialog"][0]["action"] == "dismissed"
        assert res[3] == ""


def test_run_each_step_reports_only_its_own_dialog(jcli, page):
    with page("/session_dialogs.html") as tid:
        got, rc = jcli("run", "--target", tid,
                       "--step", "click --selector #alert",
                       "--step", "click --selector #alert",
                       "--step", "eval 1 + 1")
        assert rc == 0, got
        res = [r["result"] for r in got["results"]]
        assert [len(r["dialog"]) for r in res[:2]] == [1, 1], res
        assert res[2] == 2


# --- C2/C5 through the daemon -------------------------------------------------------
def test_c2_and_c5_through_the_daemon(jcli, page, chrome, state_env, short_tmp):
    with page("/session_dialogs.html") as tid, daemon_cx(chrome, state_env, short_tmp) as cx:
        p = cx("--daemon", "click", tid, "--selector", "#alert", "--json")
        assert p.returncode == 0, p.stdout + p.stderr
        got = json.loads(p.stdout)
        assert got["dialog"][0]["message"] == "hello", got

        p = cx("--daemon", "click", tid, "--selector", "#popup", "--json")
        assert p.returncode == 0, p.stdout + p.stderr
        popup = json.loads(p.stdout)["opened"][0]["id"]
        assert popup in _pages(jcli)
        cx("close", popup)

        # a tab opened while the pooled connection sits idle is still reported
        p = cx("--daemon", "eval", tid,
               "setTimeout(() => window.open(new URL('session_popup.html', "
               "location.href).href), 100)", "--json")
        assert p.returncode == 0, p.stdout + p.stderr
        time.sleep(0.8)
        p = cx("--daemon", "click", tid, "--selector", "#plain", "--json")
        assert p.returncode == 0, p.stdout + p.stderr
        got = json.loads(p.stdout)
        assert got["navigated"] is False and got.get("opened"), got
        assert got["opened"][0]["id"] in _pages(jcli)
        cx("close", got["opened"][0]["id"])

        p = cx("--daemon", "click", tid, "--selector", "#alert", "--json")
        got = json.loads(p.stdout)
        assert p.returncode == 0 and got["dialog"][0]["message"] == "hello", got


# --- F7: deadlines ------------------------------------------------------------------
def test_f7_goto_timeout_limits_the_whole_command(jcli, tab, traffic):
    tid = tab(f"{traffic.base}/burst")
    started = time.time()
    jcli("goto", tid, f"{traffic.base}/slow", "--timeout", "1")
    assert time.time() - started < 2.5


def test_f7_goto_accepts_a_unit(jcli, tab, traffic):
    tid = tab(f"{traffic.base}/burst")
    started = time.time()
    jcli("goto", tid, f"{traffic.base}/slow", "--timeout", "800ms")
    assert time.time() - started < 2.5


def test_f7_click_timeout_caps_a_blocking_cdp_call(jcli, page):
    with page("/session_dialogs.html") as tid:
        started = time.time()
        got, rc = jcli("click", tid, "--selector", "#busy", "--timeout", "400ms")
        assert rc == 1 and got["error"]["kind"] == "timeout", got
        assert time.time() - started < 2.5


def test_f7_wait_timeout_accepts_ms_and_rejects_junk(jcli, page):
    with page("/session_dialogs.html") as tid:
        started = time.time()
        got, rc = jcli("wait", tid, "--selector", "#never", "--timeout", "500ms")
        assert rc == 1 and got["error"]["kind"] == "timeout", got
        assert 0.3 < time.time() - started < 2.5
        got, rc = jcli("wait", tid, "--selector", "#never", "--timeout", "nope")
        assert rc != 0 and got["error"]["kind"] == "bad-args", got


# --- review findings -------------------------------------------------------
def test_a_busy_page_is_waited_for_and_not_taken_for_a_wedged_one(jcli, page):
    with page("/session_dialogs.html") as tid:
        jcli("eval", tid, "setTimeout(() => { const t = Date.now(); while (Date.now() - t < 3500); }, 100); 1")
        time.sleep(0.2)
        got, rc = jcli("click", tid, "--selector", "#plain", timeout=20)
        assert rc == 0, got


def test_dialog_ends_when_its_tab_is_closed(jcli, page, spawn):
    with page("/session_dialogs.html") as tid:
        p = spawn("dialog", tid, "--accept", "--json")
        time.sleep(1.5)
        assert jcli("close", tid)[1] == 0
        assert p.wait(timeout=10) == 0


def test_expand_timeout_is_per_level(jcli, page):
    with page("/empty.html") as tid:
        # each level takes 0.7 s to appear; no single one exceeds the timeout, all three do
        jcli("eval", tid, """document.body.innerHTML = '<div role=tree id=t></div>';
          const add = (parent, names) => setTimeout(() => {
            const li = document.createElement('div');
            li.setAttribute('role', 'treeitem'); li.innerHTML = `<span>${names[0]}</span>`;
            if (names.length > 1) {
              li.setAttribute('aria-expanded', 'false');
              li.onclick = () => { li.setAttribute('aria-expanded', 'true'); li.onclick = null;
                                   const g = document.createElement('div'); g.setAttribute('role', 'group');
                                   li.append(g); add(g, names.slice(1)); };
            }
            parent.append(li);
          }, 700);
          add(document.getElementById('t'), ['One', 'Two', 'Three']); 1""")
        got, rc = jcli("expand", tid, "--path", "One > Two > Three", "--timeout", "1500")
        assert rc == 0, got
        assert [s["name"] for s in got["steps"]] == ["One", "Two", "Three"], got


def test_click_at_reports_navigation_and_dialogs(jcli, page):
    with page("/session_dialogs.html") as tid:
        box, _ = jcli("eval", tid, "(() => { const r = [...document.querySelectorAll('button,a')]"
                                   ".find(e => /alert/i.test(e.outerHTML)).getBoundingClientRect();"
                                   "return [r.left + r.width / 2, r.top + r.height / 2] })()")
        got, rc = jcli("click", tid, "--at", f"{box[0]},{box[1]}")
        assert rc == 0 and got["dialog"][0]["type"] == "alert" and got["navigated"] is False, got
