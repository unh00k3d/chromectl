"""Integration tests: a real headless Chrome, driven through the CLI.

Every assertion goes through `--json`, because that is the contract an agent
depends on — if a command's JSON shape breaks, these fail.
"""
import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time

import pytest

from .conftest import CHROME_BINARIES, free_port


# --- basics ---------------------------------------------------------------
def test_version_json(jcli):
    got, rc = jcli("version")
    assert rc == 0
    assert "Browser" in got and "webSocketDebuggerUrl" in got


def test_open_read_close_roundtrip(jcli, page):
    with page("/index.html") as tid:
        listed, _ = jcli("list")
        assert any(t["id"] == tid for t in listed)
        got, rc = jcli("read", tid)
        assert rc == 0
        assert "Hello fixture" in got["markdown"]
        assert got["chars"] > 0


def test_eval_returns_a_typed_value(jcli, page):
    with page("/index.html") as tid:
        assert jcli("eval", tid, "document.title")[0] == "chromectl fixture"
        assert jcli("eval", tid, "1 + 1")[0] == 2
        assert jcli("eval", tid, "[1,2,3]")[0] == [1, 2, 3]


def test_text_and_html(jcli, page):
    with page("/index.html") as tid:
        txt, rc = jcli("text", tid)
        assert rc == 0 and "Hello fixture" in txt["text"]
        html, rc = jcli("html", tid)
        assert rc == 0 and "<h1>" in html["html"]
        assert html["chars"] == len(html["html"])


def test_extract_fields(jcli, page):
    with page("/index.html") as tid:
        got, rc = jcli("extract", tid, "--field", "title=h1",
                       "--field", "prices=.price[]", "--field", "skus=.price[]@data-sku")
        assert rc == 0
        assert got["title"] == "Hello fixture"
        assert got["prices"] == ["9.99", "19.99"]
        assert got["skus"] == ["a1", "b2"]


def test_links_filters(jcli, page, server):
    with page("/index.html") as tid:
        ext, rc = jcli("links", tid, "--external")
        assert rc == 0
        assert any("example.com" in link["href"] for link in ext)
        assert not any(server in link["href"] for link in ext)


# --- the error contract ---------------------------------------------------
def test_failure_is_json_on_stdout_with_a_kind(jcli, page):
    with page("/index.html") as tid:
        got, rc = jcli("eval", tid, "throw new Error('boom')")
        assert rc == 1
        assert got["ok"] is False
        assert got["error"]["kind"] == "js-exception"
        assert "boom" in got["error"]["message"]


def test_unknown_target_reports_no_target(jcli):
    got, rc = jcli("read", "definitely-not-a-real-tab-xyz")
    assert rc == 1
    assert got["error"]["kind"] == "no-target"


def test_timeout_has_its_own_kind(jcli, page):
    with page("/index.html") as tid:
        got, rc = jcli("wait", tid, "--selector", "#never-appears", "--timeout", "800")
        assert rc == 1
        assert got["error"]["kind"] == "timeout"


def test_bad_args_are_reported_as_json(jcli, page):
    with page("/index.html") as tid:
        got, rc = jcli("storage", tid, "--set", "no-equals-sign")
        assert rc == 1
        assert got["error"]["kind"] == "bad-args"


# --- navigation -----------------------------------------------------------
def test_back_forward_reload(jcli, page, server):
    with page("/index.html") as tid:
        assert jcli("goto", tid, server + "/page2.html")[0]["ok"]
        back, rc = jcli("back", tid)
        assert rc == 0 and back["url"].endswith("/index.html")
        fwd, rc = jcli("forward", tid)
        assert rc == 0 and fwd["url"].endswith("/page2.html")
        rel, rc = jcli("reload", tid, "--hard")
        assert rc == 0 and rel["ok"]


def test_back_at_the_start_of_history_fails_cleanly(jcli, page):
    with page("/index.html") as tid:
        jcli("back", tid)                      # burn the one entry we have
        got, rc = jcli("back", tid)
        assert rc == 1
        assert got["error"]["kind"] == "no-history"


# --- interaction ----------------------------------------------------------
def test_snapshot_returns_refs_and_click_uses_them(jcli, page):
    with page("/index.html") as tid:
        snap, rc = jcli("snapshot", tid)
        assert rc == 0 and snap["count"] > 0
        assert not os.path.exists(".chromectl-snap.json"), "snap file must not land in the CWD"
        assert snap["refs"].startswith(os.path.expanduser("~/.chromectl"))
        button = next(e for e in snap["elements"] if e["name"] == "Go")
        clicked, rc = jcli("click", tid, "--ref", button["ref"])
        assert rc == 0 and clicked["ok"]
        assert jcli("eval", tid, "document.getElementById('res').textContent")[0] == "clicked"


def test_click_by_role_and_name(jcli, page):
    with page("/index.html") as tid:
        got, rc = jcli("click", tid, "--role", "button", "--name", "Go")
        assert rc == 0 and got["ok"]


def test_fill_form_and_submit(jcli, page):
    with page("/form.html") as tid:
        got, rc = jcli("fill-form", tid, "--set", "#user=ada", "--set", "#pass=secret",
                       "--submit", "#submit")
        assert rc == 0
        assert jcli("eval", tid, "document.getElementById('who').textContent")[0] == "ada"


def test_a11y_tree(jcli, page):
    with page("/index.html") as tid:
        got, rc = jcli("a11y", tid)
        assert rc == 0 and got["count"] > 0
        roles = {n["role"] for n in got["nodes"]}
        assert "heading" in roles and "button" in roles
        heading = next(n for n in got["nodes"] if n["role"] == "heading")
        assert heading["name"] == "Hello fixture"


# --- storage, cookies, auth ----------------------------------------------
def test_storage_read_write_clear(jcli, page):
    with page("/index.html") as tid:
        assert jcli("storage", tid)[0]["items"]["seeded"] == "yes"
        got, rc = jcli("storage", tid, "--set", "token=abc")
        assert rc == 0 and got["items"]["token"] == "abc"
        assert jcli("storage", tid, "--get", "token")[0]["value"] == "abc"
        assert jcli("storage", tid, "--remove", "token")[0]["items"].get("token") is None
        assert jcli("storage", tid, "--clear")[0]["cleared"] is True
        assert jcli("storage", tid)[0]["items"] == {}


def test_session_storage_is_a_separate_area(jcli, page):
    with page("/index.html") as tid:
        jcli("storage", tid, "--session", "--set", "s=1")
        assert jcli("storage", tid, "--session")[0]["items"]["s"] == "1"
        assert "s" not in jcli("storage", tid)[0]["items"]


def test_cookie_set_and_delete(jcli, page):
    with page("/index.html") as tid:
        cookies, rc = jcli("cookies", tid, "--set", "sid=abc123")
        assert rc == 0
        assert any(c["name"] == "sid" and c["value"] == "abc123" for c in cookies)
        after, rc = jcli("cookies", tid, "--delete", "sid")
        assert rc == 0
        assert not any(c["name"] == "sid" for c in after)


def test_auth_save_round_trips_cookies_and_storage(jcli, page, tmp_path, server):
    state = tmp_path / "state.json"
    with page("/index.html") as tid:
        jcli("cookies", tid, "--set", "sid=round-trip")
        jcli("storage", tid, "--set", "tok=xyz")
        saved, rc = jcli("auth", "save", str(state))
        assert rc == 0 and saved["cookies"] >= 1
        assert server.replace("http://", "http://") in " ".join(saved["origins"])
    body = json.loads(state.read_text())
    assert body["version"] == 1
    assert any(c["name"] == "sid" for c in body["cookies"])
    origin = next(o for o in body["origins"] if o["localStorage"])
    assert origin["localStorage"]["tok"] == "xyz"
    assert oct(state.stat().st_mode)[-3:] == "600", "a saved login must not be world-readable"


def test_auth_load_restores_into_the_browser(jcli, page, tmp_path, cli):
    state = tmp_path / "state.json"
    with page("/index.html") as tid:
        jcli("cookies", tid, "--set", "restored=yes")
        jcli("storage", tid, "--set", "fromfile=1")
        jcli("auth", "save", str(state))
        jcli("cookies", tid, "--clear")
        jcli("storage", tid, "--clear")
        assert not any(c["name"] == "restored" for c in jcli("cookies", tid)[0])
        got, rc = jcli("auth", "load", str(state))
        assert rc == 0 and got["cookies"] >= 1
        assert any(c["name"] == "restored" for c in jcli("cookies", tid)[0])
        jcli("reload", tid)
        assert jcli("storage", tid)[0]["items"].get("fromfile") == "1"


def test_auth_load_of_a_missing_file_fails_cleanly(jcli):
    got, rc = jcli("auth", "load", "/nope/not/here.json")
    assert rc == 1 and got["error"]["kind"] == "bad-args"


# --- network --------------------------------------------------------------
def test_watch_is_bounded_and_returns_requests(jcli, page, cli, server):
    with page("/index.html") as tid:
        started = time.time()
        got, rc = jcli("watch", tid, "--max", "2", timeout=30)
        assert rc == 0
        assert time.time() - started < 20, "watch --max must actually stop"
        assert "requests" in got


def test_console_collects_logs_and_uncaught_errors(jcli, page):
    with page("/noisy.html") as tid:
        got, rc = jcli("console", tid, "--max", "2", timeout=30)
        assert rc == 0
        texts = " ".join(m["text"] for m in got["messages"])
        assert "hello from the page" in texts


def test_capture_summarises_transactions(jcli, server, tmp_path):
    har = tmp_path / "out.har"
    got, rc = jcli("capture", server + "/fetcher.html", "--max", "10",
                   "--har", str(har), timeout=60)
    assert rc == 0
    urls = [t["url"] for t in got["transactions"]]
    assert any(u.endswith("/fetcher.html") for u in urls)
    assert any(u.endswith("/data.json") for u in urls)
    assert har.exists()
    assert json.loads(har.read_text())["log"]["entries"]


def _spawn(port, *args):
    return subprocess.Popen(
        [sys.executable, "-m", "chromectl", "--port", str(port)] + [str(a) for a in args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def test_intercept_stubs_a_response(jcli, page, chrome, server):
    stub = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "stub.json")
    with page("/fetcher.html") as tid:
        assert jcli("eval", tid, "document.getElementById('out').textContent")[0] == '{"real":true}'
        proc = _spawn(chrome, "intercept", tid, "--stub", f"*data.json={stub}",
                      "--max", "8", "--json")
        time.sleep(1.5)                       # let Fetch.enable land before reloading
        jcli("reload", tid)
        time.sleep(2)
        out = jcli("eval", tid, "document.getElementById('out').textContent")[0]
        stdout, _stderr = proc.communicate(timeout=30)
        assert out == '{"stubbed":true}'
        report = json.loads(stdout)
        assert report["counts"].get("stub") == 1


def test_intercept_blocks_a_request(jcli, page, chrome):
    with page("/fetcher.html") as tid:
        proc = _spawn(chrome, "intercept", tid, "--block", "*data.json*", "--max", "8", "--json")
        time.sleep(1.5)
        jcli("reload", tid)
        time.sleep(2)
        out = jcli("eval", tid, "document.getElementById('out').textContent")[0]
        stdout, _stderr = proc.communicate(timeout=30)
        assert out.startswith("ERR")
        assert json.loads(stdout)["counts"].get("block") == 1


def test_intercept_needs_something_to_do(jcli, page):
    with page("/index.html") as tid:
        got, rc = jcli("intercept", tid, "--max", "1")
        assert rc == 1 and got["error"]["kind"] == "bad-args"


def test_download_lands_a_file_under_its_real_name(jcli, page, tmp_path, server):
    with page("/index.html") as tid:
        got, rc = jcli("download", tid, "--url", server + "/payload.bin",
                       "--dir", str(tmp_path / "dl"), "--wait", "20", timeout=60)
        assert rc == 0, got
        assert got["count"] == 1
        entry = got["downloads"][0]
        assert entry["name"] == "payload.bin"
        assert entry["state"] == "completed"
        assert os.path.exists(entry["path"])
        assert os.path.getsize(entry["path"]) == 2048


# --- run ------------------------------------------------------------------
def test_run_json_reports_every_step(jcli, server):
    got, rc = jcli("run",
                   "--step", f"open {server}/form.html",
                   "--step", "wait --selector #user",
                   "--step", "fill-form --set #user=ada --set #pass=pw --submit #submit",
                   "--step", "read", timeout=120)
    assert rc == 0, got
    assert got["ok"] is True and got["failed"] == 0
    assert [r["step"] for r in got["results"]] == [1, 2, 3, 4]
    assert all(r["ok"] for r in got["results"])
    assert got["results"][0]["result"]["id"]
    assert "Sign in" in got["results"][3]["result"]["markdown"]


def test_run_carries_the_opened_tab_to_later_steps(jcli, server):
    got, rc = jcli("run",
                   "--step", f"open {server}/index.html",
                   "--step", "eval document.title", timeout=90)
    assert rc == 0
    assert got["results"][1]["result"] == "chromectl fixture"


def test_run_json_reports_a_failing_step_without_losing_the_others(jcli, server):
    got, rc = jcli("run", "--keep-going",
                   "--step", f"open {server}/index.html",
                   "--step", "wait --selector #nope --timeout 700",
                   "--step", "eval document.title", timeout=120)
    assert rc == 1
    assert got["ok"] is False and got["failed"] == 1
    assert got["results"][1]["error"]["kind"] == "timeout"
    assert got["results"][2]["ok"] is True, "--keep-going must run the remaining steps"


def test_run_stops_at_the_first_failure_by_default(jcli, server):
    got, rc = jcli("run",
                   "--step", f"open {server}/index.html",
                   "--step", "wait --selector #nope --timeout 700",
                   "--step", "eval document.title", timeout=120)
    assert rc == 1
    assert len(got["results"]) == 2, "without --keep-going the batch stops"


def test_run_needs_steps(jcli):
    got, rc = jcli("run", "--step", "  ")
    assert rc == 1 and got["error"]["kind"] == "bad-args"


# --- stealth / hooks ------------------------------------------------------
def test_hook_stealth_in_a_run_patches_fingerprints(jcli, server):
    """hook stealth registered on a tab, then a navigation, hides the headless tells.
    Expressions are single tokens on purpose so `run` injects the current tab as
    the eval target (a spaced expression would be read as `target expr...`).

    We assert on signals the bundle actually changes on a plain (non-`--stealth`)
    headless: the 800x600 screen is corrected, and patched natives still look native.
    webdriver is deliberately left at its authentic `false`, so it is not the probe."""
    got, rc = jcli("run",
                   "--step", "open about:blank",
                   "--step", "hook stealth",
                   "--step", f"goto {server}/index.html",
                   "--step", "eval screen.width>=1920",
                   "--step", "eval navigator.webdriver!==true",
                   "--step", "eval typeof(window.chrome)",
                   "--step", "eval /native/.test(Function.prototype.toString.toString())",
                   timeout=120)
    assert rc == 0, got
    r = got["results"]
    assert r[1]["result"]["kind"] == "stealth" and r[1]["result"]["ephemeral"] is False
    assert r[3]["result"] is True, "screen should be corrected off the 800x600 default"
    assert r[4]["result"] is True, "navigator.webdriver must not read true"
    assert r[5]["result"] == "object", "window.chrome should be present"
    assert r[6]["result"] is True, "Function.prototype.toString mask should look native"


def test_hook_one_shot_outside_a_run_is_flagged_ephemeral(jcli, page):
    with page("/index.html") as tid:
        got, rc = jcli("hook", "stealth", tid)
        assert rc == 0 and got["ok"]
        assert got["ephemeral"] is True, "a one-shot hook can't persist past its connection"


def test_hook_daemon_covers_a_tab_opened_after_registration(chrome, state_env, server, tmp_path):
    """The daemon-resident path re-applies via browser-level auto-attach, so a tab
    opened AFTER `hook stealth` is still patched — the thing a per-run hook can't do."""
    if not any(shutil.which(b) for b in CHROME_BINARIES):
        pytest.skip("no Chrome/Chromium on PATH")
    env = dict(state_env, HOME=str(tmp_path))     # isolate the daemon's socket/state

    def cx(*args, timeout=60):
        cmd = [sys.executable, "-m", "chromectl", "--port", str(chrome)] + [str(x) for x in args]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)

    def jcx(*args, **kw):
        p = cx(*args, "--json", **kw)
        return json.loads(p.stdout), p.returncode

    try:
        assert cx("daemon", "start").returncode == 0
        reg, rc = jcx("--daemon", "hook", "stealth")
        assert rc == 0 and reg["ok"], reg
        opened, rc = jcx("--daemon", "open", f"{server}/index.html")
        assert rc == 0, opened
        tid = opened["id"]
        w, rc = jcx("--daemon", "wait", tid, "--selector", "h1", "--timeout", "8000")
        assert rc == 0, w
        # the tab was created at a URL, so the daemon reloads it once to apply the
        # hook; the corrected screen size proves the bundle ran on this tab.
        sw, rc = jcx("--daemon", "eval", tid, "screen.width>=1920")
        assert rc == 0 and sw is True, sw
        lst, rc = jcx("--daemon", "hook", "list")
        assert any(h["id"] == "stealth" for h in lst["hooks"]), lst
        cleared, rc = jcx("--daemon", "hook", "clear")
        assert rc == 0 and cleared["removed"] >= 1
    finally:
        cx("daemon", "stop")


# --- audits ---------------------------------------------------------------
def test_seo_audit(jcli, page):
    with page("/index.html") as tid:
        got, rc = jcli("seo", tid)
        assert rc == 0
        assert got["title"] == "chromectl fixture"
        assert got["lang"] == "en"
        assert got["h1"] == ["Hello fixture"]


def test_screenshot_writes_a_png(jcli, page, tmp_path):
    shot = tmp_path / "shot.png"
    with page("/index.html") as tid:
        got, rc = jcli("screenshot", tid, "--out", str(shot), "--full")
        assert rc == 0 and got["ok"]
        assert shot.exists() and shot.read_bytes()[:4] == b"\x89PNG"


# --- the skill ------------------------------------------------------------
def test_skill_install_and_refusal_to_clobber(cli, tmp_path):
    p = cli("skill", "install", "--dir", str(tmp_path), "--json")
    assert p.returncode == 0
    dest = tmp_path / "chromectl" / "SKILL.md"
    assert dest.exists()
    assert dest.read_text().startswith("---\nname: chromectl")

    again = cli("skill", "install", "--dir", str(tmp_path), "--json")
    assert again.returncode == 1
    assert json.loads(again.stdout)["error"]["kind"] == "exists"

    forced = cli("skill", "install", "--dir", str(tmp_path), "--force", "--json")
    assert forced.returncode == 0


# --- launching something that is not Chrome, and adopting what we didn't start ---
# No Electron app exists on a CI box, so the `--app` code path is exercised with
# Chrome standing in as the "app", and the refusal path with a binary that is not a
# browser at all. The one behaviour that genuinely needs Electron — Target.createTarget
# answering "Not supported" — is covered in test_unit.py against a fake CDP instead.

def test_app_mode_injects_only_the_debug_port(manage, tmp_path):
    """`--app` must not dictate headless or a profile: an app keeps its own session.
    Chrome stands in for the app here; what's asserted is the flags we chose."""
    chrome_bin = next((shutil.which(b) for b in CHROME_BINARIES if shutil.which(b)), None)
    if not chrome_bin:
        pytest.skip("no Chrome/Chromium on PATH")
    port = free_port()
    name = f"pytest-app-{port}"
    # Chrome 136+ refuses the debug port on a default profile, so pass one explicitly —
    # which also covers the "app with opt-in isolation" branch.
    p = manage("start", "--app", chrome_bin, "--name", name, "--port", port,
               "--profile", str(tmp_path / "prof"), "--chrome-arg=--headless=new", "--json")
    try:
        assert p.returncode == 0, p.stdout + p.stderr
        got = json.loads(p.stdout)
        assert got["ok"] is True and got["port"] == port
        # it sniffs what actually answered rather than echoing how we launched it
        assert got["kind"] == "chrome", "Chrome is not Electron, and must not claim to be"
        listed = manage("--port", port, "list", "--json")
        assert listed.returncode == 0, listed.stderr
    finally:
        manage("stop", name, "--force")


def test_a_binary_that_never_opens_the_port_is_a_typed_error(manage):
    """The 'you pointed me at something that isn't Electron' case."""
    if not os.path.exists("/bin/true"):
        pytest.skip("no /bin/true")
    port = free_port()
    p = manage("start", "--app", "/bin/true", "--name", f"pytest-dead-{port}",
               "--port", port, "--wait", "3", "--json")
    assert p.returncode != 0
    got = json.loads(p.stdout)
    assert got["ok"] is False
    assert got["error"]["kind"] == "launch-failed"
    assert "code 0" in got["error"]["message"]


@pytest.fixture
def foreign_chrome(tmp_path):
    """A Chrome this suite launches by hand, NOT through chromectl.

    Adopting is only honestly tested against a process chromectl knows nothing
    about — adopting one it started would exercise the relabel path instead.
    """
    chrome_bin = next((shutil.which(b) for b in CHROME_BINARIES if shutil.which(b)), None)
    if not chrome_bin:
        pytest.skip("no Chrome/Chromium on PATH")
    port = free_port()
    proc = subprocess.Popen(
        [chrome_bin, "--headless=new", f"--remote-debugging-port={port}",
         f"--user-data-dir={tmp_path / 'foreign'}", "--no-first-run"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        for _ in range(60):
            try:
                with socket.create_connection(("127.0.0.1", port), 0.3):
                    break
            except OSError:
                time.sleep(0.25)
        else:
            pytest.skip("hand-launched Chrome never opened its port")
        yield port
    finally:
        proc.terminate()
        with contextlib.suppress(Exception):
            proc.wait(timeout=20)


def test_adopt_records_a_browser_we_did_not_start(manage, foreign_chrome):
    name = f"pytest-adopt-{foreign_chrome}"
    p = manage("adopt", foreign_chrome, "--name", name, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    got = json.loads(p.stdout)
    assert got["managed"] is False, "chromectl did not start this one"
    assert got["pid"] is None
    assert got["kind"] == "chrome"
    assert got["browser"], "should record what answered /json/version"
    assert manage("--port", foreign_chrome, "list", "--json").returncode == 0


def test_stop_refuses_to_kill_an_adopted_browser(manage, foreign_chrome):
    """The pkill fallback matches on the debug port. Without the guard, cleaning up
    an adopted entry would quit the user's real, signed-in application."""
    name = f"pytest-keep-{foreign_chrome}"
    assert manage("adopt", foreign_chrome, "--name", name, "--json").returncode == 0
    refused = manage("stop", name)
    assert refused.returncode != 0
    assert "--force" in refused.stderr and "--forget" in refused.stderr
    # the browser is untouched...
    assert manage("--port", foreign_chrome, "version", "--json").returncode == 0, \
        "a refused stop must not have killed it"
    # ...and the entry is still there, because refusing is not forgetting
    assert any(i["name"] == name for i in json.loads(manage("instances", "--json").stdout))
    # --forget drops the record and still leaves the process alone
    assert manage("stop", name, "--forget").returncode == 0
    assert manage("--port", foreign_chrome, "version", "--json").returncode == 0
    assert not any(i["name"] == name for i in json.loads(manage("instances", "--json").stdout))


def test_adopting_a_port_we_manage_keeps_its_provenance(manage):
    """Relabelling must not launder away the fact that we started it: the pid would
    be lost and `stop` would then refuse to clean up a browser that is ours, leaving
    it running with nothing left that knows how to reach it."""
    chrome_bin = next((shutil.which(b) for b in CHROME_BINARIES if shutil.which(b)), None)
    if not chrome_bin:
        pytest.skip("no Chrome/Chromium on PATH")
    port = free_port()
    started = f"pytest-mine-{port}"
    p = manage("start", "--name", started, "--port", port, "--ephemeral", "--json")
    if p.returncode != 0:
        pytest.skip(f"could not start Chrome: {p.stderr[-300:]}")
    relabelled = f"pytest-relabel-{port}"
    try:
        got = json.loads(manage("adopt", port, "--name", relabelled, "--force", "--json").stdout)
        assert got["managed"] is True, "we did start this one"
        assert got["pid"], "the pid must survive a relabel"
        # and because it survived, stop can still clean it up
        assert manage("stop", relabelled, "--purge").returncode == 0
        assert manage("--port", port, "version", "--json").returncode != 0, "should be gone"
    finally:
        manage("stop", relabelled, "--purge", "--force")
        manage("stop", started, "--purge", "--force")


def test_open_returns_a_loaded_tab_not_a_blank_one(jcli, cli, server):
    """Target.createTarget returns before the tab has navigated. If `open` hands that
    back, its --json reports url:"" and the very next step reads the blank page —
    which is exactly the `run --step 'open URL' --step 'read'` pattern the docs push."""
    got, rc = jcli("open", server + "/index.html")
    try:
        assert rc == 0, got
        assert got["url"].endswith("/index.html"), f"url not settled: {got['url']!r}"
        assert got["title"] == "chromectl fixture", f"title not settled: {got['title']!r}"
        # and it is immediately readable, with no wait in between
        title, rc2 = jcli("eval", got["id"], "document.title")
        assert rc2 == 0 and title == "chromectl fixture"
    finally:
        cli("close", got["id"])


# --- element engine (characterization: pinned before the Playwright swap) ---
def test_role_name_is_case_insensitive_substring(jcli, page):
    with page("/widgets.html") as tid:
        got, rc = jcli("click", tid, "--role", "button", "--name", "save chan")
        assert rc == 0, got
        assert jcli("eval", tid, "document.getElementById('res').textContent")[0] == "saved"


def test_text_hits_innermost(jcli, page):
    with page("/widgets.html") as tid:
        got, rc = jcli("click", tid, "--text", "deep label")
        assert rc == 0, got
        assert jcli("eval", tid, "document.getElementById('res').textContent")[0] == "deep"


def test_fill_controlled_input_fires_input(jcli, page):
    with page("/widgets.html") as tid:
        got, rc = jcli("fill", tid, "hello", "--selector", "#ctl")
        assert rc == 0, got
        assert jcli("eval", tid, "document.getElementById('mirror').textContent")[0] == "hello"
        jcli("fill", tid, "again", "--selector", "#ctl")      # replaces, never appends
        assert jcli("eval", tid, "document.getElementById('ctl').value")[0] == "again"
        assert jcli("eval", tid, "document.getElementById('mirror').textContent")[0] == "again"


def test_hover_fires_mouseenter(jcli, page):
    with page("/widgets.html") as tid:
        got, rc = jcli("hover", tid, "--selector", "#hov")
        assert rc == 0, got
        assert jcli("eval", tid, "document.getElementById('hovres').textContent")[0] == "hovered"


def test_wait_text_appears(jcli, page):
    with page("/widgets.html") as tid:
        got, rc = jcli("wait", tid, "--text", "arrived later", "--timeout", "5000")
        assert rc == 0 and got["ok"], got


def test_wait_selector_gone(jcli, page):
    with page("/widgets.html") as tid:
        got, rc = jcli("wait", tid, "--selector", "#bye", "--gone", "--timeout", "5000")
        assert rc == 0 and got["ok"], got
        assert jcli("eval", tid, "!!document.getElementById('bye')")[0] is False


def test_wait_times_out_with_kind(jcli, page):
    with page("/widgets.html") as tid:
        got, rc = jcli("wait", tid, "--selector", "#never", "--timeout", "800")
        assert rc == 1 and got["error"]["kind"] == "timeout"


def test_wait_network_idle(jcli, page):
    with page("/widgets.html") as tid:
        got, rc = jcli("wait", tid, "--network-idle", "--timeout", "8000")
        assert rc == 0 and got["ok"], got
        assert jcli("eval", tid, "window.__fetched === true")[0] is True


def test_fill_form_enter_submits(jcli, page):
    with page("/widgets.html") as tid:
        got, rc = jcli("fill-form", tid, "--set", "#q=needle", "--enter")
        assert rc == 0 and got["submitted"], got
        assert jcli("eval", tid, "document.getElementById('res').textContent")[0] == "submitted:needle"


def test_fill_select_by_label(jcli, page):
    with page("/widgets.html") as tid:
        got, rc = jcli("fill", tid, "Beta", "--selector", "#sel")
        assert rc == 0, got
        assert jcli("eval", tid, "document.getElementById('sel').value")[0] == "b"


def test_click_obscured_reports_cover(jcli, page):
    with page("/widgets.html") as tid:
        got, rc = jcli("click", tid, "--selector", "#under", "--timeout", "1500")
        assert rc == 1 and got["error"]["kind"] == "timeout", got
        assert "obscured" in got["error"]["message"]
        assert jcli("eval", tid, "document.getElementById('res').textContent")[0] == "idle"


def test_run_click_after_goto(jcli, server):
    got, rc = jcli("run",
                   "--step", f"open {server}/form.html",
                   "--step", f"goto {server}/index.html",
                   "--step", "click --role button --name Go",
                   "--step", "eval \"document.getElementById('res').textContent\"", timeout=120)
    assert rc == 0, got
    assert got["results"][3]["result"] == "clicked"


def test_element_commands_need_no_playwright():
    import pathlib
    src = (pathlib.Path(__file__).resolve().parent.parent / "chromectl").glob("*.py")
    assert not any("playwright" in p.read_text() for p in src)


# --- AX snapshot + sturdy refs (spa.html renders ~1.2s after load) -----------
def _res(jcli, tid):
    return jcli("eval", tid, "document.getElementById('res').textContent")[0]


def _ready(jcli, tid):
    got, rc = jcli("wait", tid, "--text", "Yönetsel", "--timeout", "8000")
    assert rc == 0, got


def test_snapshot_sees_aria_widgets(jcli, page):
    with page("/spa.html") as tid:
        _ready(jcli, tid)
        snap, rc = jcli("snapshot", tid)
        assert rc == 0, snap
        roles = {e["role"] for e in snap["elements"]}
        assert {"treeitem", "combobox", "checkbox", "switch", "link", "button"} <= roles, roles
        names = [e["name"] for e in snap["elements"]]
        assert any("Open Card" in n for n in names), names
        assert any("Delegated Tile" in n for n in names), names
        assert "Shadow Btn" in names
        tree = next(e for e in snap["elements"] if e["role"] == "treeitem" and e["name"] == "Yönetsel İşlemler")
        assert tree["states"].get("expanded") is False
        assert all("backendNodeId" in e for e in snap["elements"])


def test_snapshot_does_not_list_the_delegating_root(jcli, page):
    with page("/spa.html") as tid:
        _ready(jcli, tid)
        snap, _ = jcli("snapshot", tid)
        assert not any(e["selector"] == "#app" for e in snap["elements"])


def test_tree_expands_three_levels_by_role(jcli, page):
    with page("/spa.html") as tid:
        _ready(jcli, tid)
        for name in ("yönetsel", "İş Akışı", "Onay Ekranı"):
            got, rc = jcli("click", tid, "--role", "treeitem", "--name", name)
            assert rc == 0, got
        assert _res(jcli, tid) == "Onay Ekranı"


def test_clicks_reach_card_tile_and_shadow(jcli, page):
    with page("/spa.html") as tid:
        _ready(jcli, tid)
        assert jcli("click", tid, "--text", "Open Card")[1] == 0
        assert _res(jcli, tid) == "card"
        assert jcli("click", tid, "--text", "Delegated Tile")[1] == 0
        assert _res(jcli, tid) == "tile"
        assert jcli("click", tid, "--role", "button", "--name", "Shadow Btn")[1] == 0
        assert _res(jcli, tid) == "shadow"


def test_ref_survives_sibling_insert(jcli, page):
    with page("/spa.html") as tid:
        _ready(jcli, tid)
        snap, _ = jcli("snapshot", tid)
        ayarlar = next(e for e in snap["elements"] if e["role"] == "treeitem" and e["name"] == "Ayarlar")
        assert jcli("click", tid, "--role", "treeitem", "--name", "Yönetsel İşlemler")[1] == 0
        got, rc = jcli("click", tid, "--ref", ayarlar["ref"])
        assert rc == 0, got
        assert _res(jcli, tid) == "Ayarlar"


def test_ref_refound_after_rerender(jcli, page):
    with page("/spa.html") as tid:
        _ready(jcli, tid)
        snap, _ = jcli("snapshot", tid)
        ayarlar = next(e for e in snap["elements"] if e["role"] == "treeitem" and e["name"] == "Ayarlar")
        jcli("eval", tid, "(() => { const li = document.querySelector('[data-label=Ayarlar]');"
                          " li.replaceWith(li.cloneNode(true)); return 1 })()")
        got, rc = jcli("click", tid, "--ref", ayarlar["ref"])
        assert rc == 0, got
        assert got.get("refound") is True
        assert _res(jcli, tid) == "Ayarlar"


def test_ref_gone_is_clear(jcli, page):
    with page("/spa.html") as tid:
        _ready(jcli, tid)
        snap, _ = jcli("snapshot", tid)
        ayarlar = next(e for e in snap["elements"] if e["role"] == "treeitem" and e["name"] == "Ayarlar")
        jcli("eval", tid, "document.querySelector('[data-label=Ayarlar]').remove()")
        got, rc = jcli("click", tid, "--ref", ayarlar["ref"])
        assert rc == 1 and got["error"]["kind"] == "not-found", got
        assert "run `snapshot` again" in got["error"]["message"]


def test_refs_files_are_per_tab(jcli, page):
    with page("/index.html") as one, page("/widgets.html") as two:
        s1, _ = jcli("snapshot", one)
        s2, _ = jcli("snapshot", two)
        assert s1["refs"] != s2["refs"]
        go = next(e for e in s1["elements"] if e["name"] == "Go")
        got, rc = jcli("click", one, "--ref", go["ref"])
        assert rc == 0, got
        assert _res(jcli, one) == "clicked"


def test_snapshot_no_save(jcli, page):
    with page("/index.html") as tid:
        first, _ = jcli("snapshot", tid)
        before = os.path.getmtime(first["refs"])
        time.sleep(0.05)
        got, rc = jcli("snapshot", tid, "--no-save")
        assert rc == 0 and got["refs"] is None
        assert os.path.getmtime(first["refs"]) == before


def test_snapshot_max(jcli, page):
    with page("/widgets.html") as tid:
        got, rc = jcli("snapshot", tid, "--max", "2")
        assert rc == 0 and got["count"] == 2


def test_wait_text_ignores_script_source(jcli, page):
    # spa.html's inline <script> contains "Yönetsel" long before the tree renders
    with page("/spa.html") as tid:
        got, rc = jcli("wait", tid, "--text", "Yönetsel", "--timeout", "8000")
        assert rc == 0, got
        assert jcli("eval", tid, "!!document.getElementById('tree')")[0] is True


# --- SPA readiness: goto --wait, same-document nav, hints; eval scoping -------
def test_goto_wait_networkidle_then_snapshot(jcli, page, server):
    with page("/index.html") as tid:
        got, rc = jcli("goto", tid, f"{server}/spa.html", "--wait", "networkidle")
        assert rc == 0 and got["loaded"], got
        snap, _ = jcli("snapshot", tid)
        assert any(e["role"] == "treeitem" for e in snap["elements"]), snap["elements"]


def test_goto_wait_for_text(jcli, page, server):
    with page("/index.html") as tid:
        got, rc = jcli("goto", tid, f"{server}/spa.html", "--wait-for-text", "Ayarlar")
        assert rc == 0, got
        assert jcli("eval", tid, "!!document.getElementById('tree')")[0] is True


def test_goto_wait_for_selector_times_out(jcli, page, server):
    with page("/index.html") as tid:
        got, rc = jcli("goto", tid, f"{server}/index.html", "--wait-for-selector", "#never",
                       "--timeout", "2")
        assert rc == 1 and got["error"]["kind"] == "timeout", got


def test_goto_hash_route_returns_fast(jcli, page, server):
    with page("/spa.html") as tid:
        t0 = time.time()
        got, rc = jcli("goto", tid, f"{server}/spa.html#/b")
        assert rc == 0, got
        assert got["sameDocument"] is True and got["loaded"] is True
        assert time.time() - t0 < 5


def test_goto_hint_on_unrendered(jcli, page, server):
    with page("/index.html") as tid:
        got, rc = jcli("goto", tid, f"{server}/spa.html")
        assert rc == 0, got
        assert "wait --network-idle" in got.get("hint", ""), got


def test_goto_no_hint_on_a_plain_page(jcli, page, server):
    with page("/index.html") as tid:
        got, rc = jcli("goto", tid, f"{server}/form.html")
        assert rc == 0 and "hint" not in got, got


def test_snapshot_hint_when_empty(jcli, page):
    with page("/empty.html") as tid:
        got, rc = jcli("snapshot", tid)
        assert rc == 0 and got["count"] == 0
        assert "a11y" in got["hint"] and "wait --network-idle" in got["hint"]


def test_eval_redeclare_const(jcli, page):
    with page("/index.html") as tid:
        assert jcli("eval", tid, "const items = 1; items") == (1, 0)
        assert jcli("eval", tid, "const items = 1; items") == (1, 0)


def test_eval_single_positional_is_the_expression(jcli, page):
    with page("/index.html"):
        got, rc = jcli("eval", "1 + 1")
        assert (got, rc) == (2, 0)


def test_eval_file(jcli, page, tmp_path):
    with page("/index.html") as tid:
        f = tmp_path / "s.js"
        f.write_text("const y = 2;\ny * 3\n")
        assert jcli("eval", tid, "--file", f) == (6, 0)


# --- expand --path + SPA guidance ---------------------------------------------
def test_expand_path_three_levels(jcli, page):
    with page("/spa.html") as tid:
        _ready(jcli, tid)
        got, rc = jcli("expand", tid, "--path", "Yönetsel İşlemler > İş Akışı > Onay Ekranı")
        assert rc == 0, got
        assert [s["action"] for s in got["steps"]] == ["expanded", "expanded", "clicked"]
        assert _res(jcli, tid) == "Onay Ekranı"


def test_expand_path_is_idempotent(jcli, page):
    with page("/spa.html") as tid:
        _ready(jcli, tid)
        assert jcli("expand", tid, "--path", "Yönetsel İşlemler > İş Akışı")[1] == 0
        got, rc = jcli("expand", tid, "--path", "Yönetsel İşlemler > İş Akışı > Taslaklar")
        assert rc == 0, got
        assert [s["action"] for s in got["steps"]] == ["already-expanded", "already-expanded", "clicked"]
        assert _res(jcli, tid) == "Taslaklar"


def test_expand_path_missing_segment(jcli, page):
    with page("/spa.html") as tid:
        _ready(jcli, tid)
        got, rc = jcli("expand", tid, "--path", "Yönetsel İşlemler > Nope", "--timeout", "1500")
        assert rc == 1 and got["error"]["kind"] == "not-found", got
        assert "Nope" in got["error"]["message"]


def test_snapshot_footer_suggests_role_form(cli, page):
    with page("/spa.html") as tid:
        cli("wait", tid, "--text", "Yönetsel", "--timeout", "8000")
        out = cli("snapshot", tid).stdout
        assert "--role treeitem --name" in out


def test_skill_has_spa_section(jcli):
    p = subprocess.run([sys.executable, "-m", "chromectl", "skill", "print"],
                       capture_output=True, text=True, timeout=60)
    assert "SPAs and custom widgets" in p.stdout
    assert "eval reads, never clicks" in p.stdout


# --- small items ----------------------------------------------------------------
def test_text_hint_when_busy(jcli, page):
    with page("/busy.html") as tid:
        got, rc = jcli("text", tid)
        assert rc == 0 and "wait --network-idle" in got.get("hint", ""), got


def test_text_no_hint_on_a_plain_page(jcli, page):
    with page("/index.html") as tid:
        got, rc = jcli("text", tid)
        assert rc == 0 and "hint" not in got, got


def test_screenshot_default_path_is_temp_not_cwd(jcli, page, tmp_path, monkeypatch):
    import tempfile
    with page("/index.html") as tid:
        got, rc = jcli("screenshot", tid)
        assert rc == 0, got
        out = got["out"]
        try:
            assert os.path.dirname(out) == os.path.realpath(tempfile.gettempdir()) or \
                os.path.dirname(out) == tempfile.gettempdir()
            assert os.path.basename(out).startswith("127.0.0.1-") and out.endswith(".png")
            assert os.path.exists(out)
        finally:
            if os.path.exists(out):
                os.remove(out)


# --- final-review fixes ----------------------------------------------------------
def test_click_on_a_moving_element_times_out(jcli, page):
    with page("/widgets.html") as tid:
        t0 = time.time()
        got, rc = jcli("click", tid, "--selector", "#mover", "--timeout", "1500", timeout=30)
        assert rc == 1 and got["error"]["kind"] == "timeout", got
        assert time.time() - t0 < 15


def test_click_expanded_treeitem_hits_its_own_row(jcli, page):
    with page("/spa.html") as tid:
        _ready(jcli, tid)
        assert jcli("click", tid, "--role", "treeitem", "--name", "Yönetsel İşlemler")[1] == 0
        got, rc = jcli("click", tid, "--role", "treeitem", "--name", "Yönetsel İşlemler")
        assert rc == 0, got
        assert _res(jcli, tid) == "Yönetsel İşlemler"
        assert jcli("eval", tid, "document.querySelector('[data-label=\"Yönetsel İşlemler\"]')"
                                 ".getAttribute('aria-expanded')")[0] == "false"


def test_click_element_taller_than_viewport(jcli, page):
    with page("/widgets.html") as tid:
        got, rc = jcli("click", tid, "--selector", "#tall", "--timeout", "3000")
        assert rc == 0, got
        assert _res(jcli, tid) == "tall"


def test_run_network_idle_keeps_emulated_throttle(jcli, server):
    got, rc = jcli("run",
                   "--step", f"open {server}/widgets.html",
                   "--step", "emulate --throttle offline",
                   "--step", "wait --network-idle --timeout 3000",
                   "--step", "eval \"fetch('/data.json').then(() => 'online', () => 'offline')\"",
                   timeout=120)
    assert rc == 0, got
    assert got["results"][3]["result"] == "offline"


def test_fill_form_enter_on_missing_field_is_json(jcli, page):
    with page("/widgets.html") as tid:
        got, rc = jcli("fill-form", tid, "--set", "#missing=x", "--enter", "--timeout", "800")
        assert rc == 1 and got["ok"] is False and got["error"]["kind"] == "timeout", got


def test_ref_refound_with_a_long_name(jcli, page):
    with page("/widgets.html") as tid:
        snap, _ = jcli("snapshot", tid)
        e = next(e for e in snap["elements"] if e["name"].startswith("Approve the quarterly"))
        jcli("eval", tid, "(() => { const b = document.getElementById('longname');"
                          " const c = b.cloneNode(true); b.replaceWith(c);"
                          " c.addEventListener('click', () => { document.getElementById('res').textContent = 'long'; });"
                          " return 1 })()")
        got, rc = jcli("click", tid, "--ref", e["ref"])
        assert rc == 0 and got.get("refound") is True, got
        assert _res(jcli, tid) == "long"


def test_text_matches_turkish_dotted_capital_i(jcli, page):
    with page("/widgets.html") as tid:
        got, rc = jcli("click", tid, "--text", "istanbul şubesi")
        assert rc == 0, got
        assert _res(jcli, tid) == "ist"


def test_ref_inside_iframe_says_so(jcli, page):
    with page("/widgets.html") as tid:
        snap, _ = jcli("snapshot", tid)
        e = next(e for e in snap["elements"] if e["name"] == "Frame Btn")
        assert e.get("frame") is True
        got, rc = jcli("click", tid, "--ref", e["ref"])
        assert rc == 1 and got["error"]["kind"] == "bad-args", got
        assert "iframe" in got["error"]["message"]


def test_eval_awaits_a_promise(jcli, page):
    with page("/index.html") as tid:
        assert jcli("eval", tid, "Promise.resolve(5)") == (5, 0)
        assert jcli("eval", tid, "fetch('/data.json').then(r => r.json())") == ({"real": True}, 0)
