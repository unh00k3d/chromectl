"""Daemon lane: concurrent per-tab locking, per-instance hooks and per-tab capture buffers."""
import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time

import pytest

from .conftest import MOCK_KEYCHAIN, free_port


def _wire(sock_path, req, timeout=60):
    """One request/response over the daemon's Unix socket (the same wire `cx` speaks)."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(sock_path)
    f = s.makefile("rwb")
    try:
        f.write((json.dumps(req) + "\n").encode())
        f.flush()
        line = f.readline()
        if not line:
            raise EOFError("daemon closed the connection")
        return json.loads(line)
    finally:
        with contextlib.suppress(Exception):
            f.close()
        s.close()


class Daemon:
    def __init__(self, env, sock, chrome):
        self.env, self.sock, self.chrome = env, sock, chrome

    def op(self, req, timeout=60):
        return _wire(self.sock, req, timeout=timeout)

    def run(self, *args, port=None, json_mode=True, timeout=60):
        argv = ["--port", str(self.chrome if port is None else port)]
        argv += [str(a) for a in args]
        if json_mode:
            argv.append("--json")
        resp = _wire(self.sock, {"argv": argv}, timeout=timeout)
        payload = None
        if json_mode and resp.get("stdout", "").strip():
            payload = json.loads(resp["stdout"])
        return payload, resp


@pytest.fixture
def daemon(chrome, state_env, short_tmp):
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


# --- locking ---------------------------------------------------------------
def test_parallel_tabs_do_not_block_each_other(daemon, tab, server):
    ta = tab(f"{server}/index.html")
    tb = tab(f"{server}/index.html")
    slow = {}

    def run_slow():
        slow["res"] = daemon.run("wait", ta, "--selector", "#never", "--timeout", "4s")

    th = threading.Thread(target=run_slow)
    th.start()
    time.sleep(0.4)
    started = time.time()
    got, resp = daemon.run("eval", tb, "1 + 1")
    elapsed = time.time() - started
    st_started = time.time()
    st = daemon.op({"op": "status"})
    st_elapsed = time.time() - st_started
    th.join(timeout=15)
    assert got == 2 and resp["code"] == 0, resp
    assert elapsed < 1.0, f"eval on another tab took {elapsed:.2f}s behind the wait"
    assert st.get("ok") is True and st_elapsed < 1.0, f"daemon status took {st_elapsed:.2f}s"
    assert slow["res"][1]["code"] == 1, slow["res"][1]


def test_concurrent_evals_stay_with_their_caller(daemon, tab, server):
    tids = [tab(f"{server}/index.html") for _ in range(4)]
    errors = []

    def worker(i):
        try:
            for j in range(25):
                tid = tids[i % 4]
                val = i * 1000 + j + 7
                if (i + j) % 2 == 0:
                    got, resp = daemon.run("eval", tid, f"{val} + 0")
                    if resp["code"] != 0 or got != val:
                        errors.append((i, j, "json", got, resp))
                elif j % 5 == 0:             # rich-rendered output through the shared console
                    _got, resp = daemon.run("eval", tid, f"({{v: {val}}})", json_mode=False)
                    if resp["code"] != 0 or f'"v": {val}' not in resp["stdout"]:
                        errors.append((i, j, "rich", resp))
                else:
                    _got, resp = daemon.run("eval", tid, f"{val} + 0", json_mode=False)
                    if resp["code"] != 0 or resp["stdout"].strip() != str(val):
                        errors.append((i, j, "human", resp))
        except Exception as e:                  # noqa: BLE001 - reported below
            errors.append((i, "exception", repr(e)))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=60)
    assert not any(th.is_alive() for th in threads), "a worker never finished"
    assert not errors, errors[:5]


def test_same_tab_commands_run_in_order(daemon, page):
    with page("/index.html") as tid:
        first = {}

        def run_first():
            started = time.time()
            first["res"] = daemon.run(
                "eval", tid, "new Promise(r => setTimeout(() => r('first'), 800))")
            first["started"], first["ended"] = started, time.time()

        th = threading.Thread(target=run_first)
        th.start()
        time.sleep(0.2)
        started2 = time.time()
        got2, resp2 = daemon.run("eval", tid, "'second'")
        ended2 = time.time()
        th.join(timeout=10)
        got1, resp1 = first["res"]
        assert resp1["code"] == 0 and got1 == "first", resp1
        assert resp2["code"] == 0 and got2 == "second", resp2
        assert started2 < first["ended"], "the second command did not overlap the first"
        assert ended2 >= first["ended"] - 0.05, "the second command overtook the first"


def test_daemon_stop_answers_while_command_runs(daemon, page):
    with page("/index.html") as tid:
        done = {}

        def run_slow():
            try:
                done["res"] = daemon.run("wait", tid, "--selector", "#never", "--timeout", "8s")
            except Exception as e:              # noqa: BLE001 - the daemon may drop the socket
                done["err"] = repr(e)

        th = threading.Thread(target=run_slow)
        th.start()
        time.sleep(0.5)
        started = time.time()
        p = subprocess.run([sys.executable, "-m", "chromectl", "daemon", "stop"],
                           capture_output=True, text=True, timeout=10, env=daemon.env)
        elapsed = time.time() - started
        assert p.returncode == 0, p.stdout + p.stderr
        assert elapsed < 2.0, f"daemon stop took {elapsed:.2f}s with a command running"
        th.join(timeout=6)
        assert not th.is_alive(), "the slow command should end when the daemon stops"


def test_client_disconnect_releases_tab_lock(daemon, page):
    with page("/index.html") as tid:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(daemon.sock)
        req = {"argv": ["--port", str(daemon.chrome), "wait", tid,
                        "--selector", "#never", "--timeout", "800ms", "--json"]}
        s.sendall((json.dumps(req) + "\n").encode())
        time.sleep(0.2)
        s.close()                                # hang up mid-command
        time.sleep(0.9)                          # let the orphaned command end
        started = time.time()
        got, resp = daemon.run("eval", tid, "5")
        assert resp["code"] == 0 and got == 5, resp
        assert time.time() - started < 1.5, "disconnected command kept the tab lock"


def test_run_command_releases_output_buffers_when_dispatch_raises(monkeypatch):
    from chromectl import cli as cx
    from chromectl import daemon as d
    seen = {}

    def boom(args):
        print("partial output")
        seen["buf"] = getattr(d._OUT_TLS, "stdout", None)
        raise RuntimeError("boom")

    monkeypatch.setattr(cx, "dispatch", boom)
    monkeypatch.setattr(sys, "stdout", d._StreamProxy(sys.stdout, "stdout"))
    monkeypatch.setattr(sys, "stderr", d._StreamProxy(sys.stderr, "stderr"))
    res = d._run_command(cx, ["eval", "x", "1", "--json"])
    assert res["code"] == 1 and "boom" in res["stderr"], res
    assert "partial output" in res["stdout"], res
    assert seen["buf"] is not None
    assert getattr(d._OUT_TLS, "stdout", None) is None
    assert getattr(d._OUT_TLS, "stderr", None) is None


def test_daemon_survives_a_rejected_command(daemon):
    resp = _wire(daemon.sock, {"argv": ["no-such-command"]})
    assert resp["code"] != 0, resp
    assert daemon.op({"op": "ping"}) == {"ok": True}


# --- hooks per instance -----------------------------------------------------
def _poll_eval(daemon, port, tid, expr, want, timeout=8):
    deadline = time.time() + timeout
    got = None
    while time.time() < deadline:
        got, resp = daemon.run("eval", tid, expr, port=port)
        if resp["code"] == 0 and got == want:
            return got
        time.sleep(0.2)
    return got


def _start_instance(state_env, name, port):
    p = subprocess.run([sys.executable, "-m", "chromectl", "start", "--name", name,
                        "--port", str(port), "--ephemeral",
                        f"--chrome-arg={MOCK_KEYCHAIN}", "--json"],
                       capture_output=True, text=True, timeout=120, env=state_env)
    assert p.returncode == 0, p.stdout + p.stderr


def _stop_instance(state_env, name):
    with contextlib.suppress(Exception):
        subprocess.run([sys.executable, "-m", "chromectl", "stop", name, "--purge",
                        "--force", "--json"], capture_output=True, text=True, timeout=60,
                       env=state_env)


def _wait_port_down(port, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), 0.3):
                time.sleep(0.1)
        except OSError:
            return
    raise AssertionError(f"port {port} never went down")


@pytest.fixture
def second(state_env):
    port = free_port()
    name = f"daemon-second-{port}"
    _start_instance(state_env, name, port)
    try:
        yield port
    finally:
        _stop_instance(state_env, name)


def test_hooks_are_per_instance_and_remove_only_where_addressed(daemon, second, server, chrome):
    reg_a, ra = daemon.run("hook", "add", "--id", "mark",
                           "--source", "window.__MARK = 'one'", port=chrome)
    reg_b, rb = daemon.run("hook", "add", "--id", "mark",
                           "--source", "window.__MARK = 'two'", port=second)
    assert ra["code"] == 0 and reg_a["id"] == "mark", reg_a
    assert rb["code"] == 0 and reg_b["id"] == "mark", reg_b
    assert reg_a.get("instance") != reg_b.get("instance")

    la, _ = daemon.run("hook", "list", port=chrome)
    lb, _ = daemon.run("hook", "list", port=second)
    assert la["attached"] is True and lb["attached"] is True
    assert [h["id"] for h in la["hooks"]] == ["mark"]
    assert [h["id"] for h in lb["hooks"]] == ["mark"]
    assert la["hooks"][0]["instance"] != lb["hooks"][0]["instance"]
    assert la["hooks"][0]["attached"] is True and lb["hooks"][0]["attached"] is True

    opened = []
    try:
        oa, r = daemon.run("open", f"{server}/index.html", port=chrome)
        assert r["code"] == 0, r
        ob, r = daemon.run("open", f"{server}/index.html", port=second)
        assert r["code"] == 0, r
        opened = [(chrome, oa["id"]), (second, ob["id"])]
        assert _poll_eval(daemon, chrome, oa["id"], "window.__MARK", "one") == "one"
        assert _poll_eval(daemon, second, ob["id"], "window.__MARK", "two") == "two"

        rm, r = daemon.run("hook", "remove", "--id", "mark", port=chrome)
        assert r["code"] == 0 and rm["removed"] is True, rm
        la, _ = daemon.run("hook", "list", port=chrome)
        lb, _ = daemon.run("hook", "list", port=second)
        assert la["hooks"] == [], la
        assert [h["id"] for h in lb["hooks"]] == ["mark"] and lb["attached"] is True, lb

        # a tab opened on the other instance still gets its hook
        oc, r = daemon.run("open", f"{server}/index.html", port=second)
        assert r["code"] == 0, r
        opened.append((second, oc["id"]))
        assert _poll_eval(daemon, second, oc["id"], "window.__MARK", "two") == "two"
    finally:
        for port, tid in opened:
            with contextlib.suppress(Exception):
                daemon.run("close", tid, port=port)
        for port in (chrome, second):
            with contextlib.suppress(Exception):
                daemon.run("hook", "clear", port=port)


def test_hooks_survive_browser_restart_and_reattach(daemon, state_env, server):
    port = free_port()
    name = f"hook-restart-{port}"
    _start_instance(state_env, name, port)
    try:
        reg, r = daemon.run("hook", "add", "--id", "keep",
                            "--source", "window.__KEEP = 'yes'", port=port)
        assert r["code"] == 0 and reg["id"] == "keep", reg
        lst, _ = daemon.run("hook", "list", port=port)
        assert lst["attached"] is True and lst["hooks"][0]["id"] == "keep"

        _stop_instance(state_env, name)
        _wait_port_down(port)
        deadline = time.time() + 8
        while time.time() < deadline:
            lst, _ = daemon.run("hook", "list", port=port)
            if lst.get("attached") is False:
                break
            time.sleep(0.25)
        assert lst["attached"] is False, lst
        assert [h["id"] for h in lst["hooks"]] == ["keep"], lst
        assert lst["hooks"][0]["attached"] is False, lst

        _start_instance(state_env, name, port)
        deadline = time.time() + 12
        while time.time() < deadline:
            lst, _ = daemon.run("hook", "list", port=port)
            if lst.get("attached") is True:
                break
            time.sleep(0.25)
        assert lst["attached"] is True, lst

        opened, r = daemon.run("open", f"{server}/index.html", port=port)
        assert r["code"] == 0, r
        try:
            assert _poll_eval(daemon, port, opened["id"], "window.__KEEP", "yes") == "yes"
        finally:
            daemon.run("close", opened["id"], port=port)
    finally:
        with contextlib.suppress(Exception):
            daemon.run("hook", "clear", port=port)
        _stop_instance(state_env, name)


# --- capture buffers --------------------------------------------------------
def _wait_buffer_count(daemon, tid, n=1, timeout=6):
    deadline = time.time() + timeout
    info = {}
    while time.time() < deadline:
        info, resp = daemon.run("buffer", "list", tid)
        if resp["code"] == 0 and info["count"] >= n:
            return info
        time.sleep(0.15)
    raise AssertionError(f"buffer {tid} never recorded {n}: {info}")


def test_buffers_are_per_tab_and_report_a_closed_tab(daemon, tab, server, jcli):
    t1 = tab(f"{server}/index.html")
    t2 = tab(f"{server}/page2.html")
    a, ra = daemon.run("buffer", "start", t1, "--maxlen", "10")
    b, rb = daemon.run("buffer", "start", t2, "--maxlen", "20")
    assert ra["code"] == 0 and a["id"] == t1, (a, ra)
    assert rb["code"] == 0 and b["id"] == t2, (b, rb)

    assert daemon.run("goto", t1, f"{server}/index.html?buf=1")[1]["code"] == 0
    assert daemon.run("goto", t2, f"{server}/page2.html?buf=2")[1]["code"] == 0
    i1 = _wait_buffer_count(daemon, t1)
    i2 = _wait_buffer_count(daemon, t2)
    assert i1["running"] is True and i1["id"] == t1, i1
    assert i2["running"] is True and i2["id"] == t2, i2
    assert any("index.html" in (x["url"] or "") for x in i1["transactions"]), i1
    assert any("page2.html" in (x["url"] or "") for x in i2["transactions"]), i2

    latest, _ = daemon.run("buffer", "list")
    assert latest["id"] == t2 and latest["running"] is True, latest

    # a request only in tab 1's buffer is what replay --last finds for tab 1
    ev, er = daemon.run("eval", t1,
                        f"fetch('{server}/data.json?t1only=1').then(r => r.status)")
    assert er["code"] == 0 and ev == 200, (ev, er)
    deadline = time.time() + 6
    while time.time() < deadline:
        cur, _ = daemon.run("buffer", "list", t1)
        if any("t1only=1" in (x["url"] or "") for x in cur["transactions"]):
            break
        time.sleep(0.15)
    assert any("t1only=1" in (x["url"] or "") for x in cur["transactions"]), cur
    rep, rr = daemon.run("replay", "--last=1", t1, "--bodycap", "40")
    assert rr["code"] == 0 and rep["ok"] is True, (rep, rr)
    assert "t1only=1" in rep["request"]["url"], rep

    stopped, rs = daemon.run("buffer", "stop", t1)
    assert rs["code"] == 0 and stopped["stopped"] is True, stopped
    still, _ = daemon.run("buffer", "list", t2)
    assert still["running"] is True, still
    latest, _ = daemon.run("buffer", "list")
    assert latest["id"] == t2 and latest["running"] is True, latest

    t3 = tab(f"{server}/empty.html")
    c, rc = daemon.run("buffer", "start", t3)
    assert rc["code"] == 0 and c["id"] == t3, (c, rc)
    jcli("close", t3)
    deadline = time.time() + 6
    closed = {}
    while time.time() < deadline:
        closed, _ = daemon.run("buffer", "list", t3)
        if closed.get("running") is False and closed.get("closed") is True:
            break
        time.sleep(0.2)
    assert closed["running"] is False and closed["closed"] is True, closed
    _got, human = daemon.run("buffer", "list", t3, json_mode=False)
    assert human["code"] == 0 and "closed" in human["stdout"].lower(), human

    daemon.run("buffer", "stop", t2)
    daemon.run("buffer", "stop", t3)


# --- review findings --------------------------------------------------------
def test_waiting_for_a_busy_tab_counts_against_the_timeout(daemon, page):
    with page("/index.html") as tid:
        th = threading.Thread(target=daemon.run, args=(
            "wait", tid, "--selector", "#never", "--timeout", "5s"))
        th.start()
        time.sleep(0.5)
        started = time.time()
        got, resp = daemon.run("wait", tid, "--selector", "body", "--timeout", "800ms")
        took = time.time() - started
        th.join(timeout=15)
        assert got["error"]["kind"] == "timeout" and "another command" in got["error"]["message"], got
        assert took < 2.5, f"waited {took:.1f}s with --timeout 800ms"


def test_a_lock_is_released_after_its_connection_left_the_pool():
    from chromectl import cli, session
    lock, order = session._CmdLock(), []

    def holder():
        lock.acquire()
        order.append("held")
        cli._release_pool_locks()          # the connection is not in the pool (evicted)

    th = threading.Thread(target=holder)
    th.start()
    th.join(timeout=5)
    assert order == ["held"] and lock.owner() is None
    assert lock.acquire(timeout=0.5), "the lock of an evicted connection was never released"
    lock.release_one()


def test_a_nested_connect_leaves_the_connection_in_use():
    from chromectl import session
    c = object.__new__(session.CDP)
    c._pooled, c._idle, c._cmd_lock = True, False, session._CmdLock()
    c._cmd_lock.acquire()
    c._cmd_lock.acquire()
    c.close()
    assert c._idle is False and c._cmd_lock.held() == 1
    c.close()
    assert c._idle is True and c._cmd_lock.owner() is None


def test_ended_captures_are_pruned(monkeypatch):
    from chromectl import daemon as d
    monkeypatch.setattr(d, "_CAPTURES", {})
    monkeypatch.setattr(d, "_STOPPED", {})
    for i in range(30):
        cap = d._Capture("localhost", 1, {"id": f"T{i}", "url": "u"}, 5)
        cap.started, cap.state = i, "stopped" if i else "running"
        (d._STOPPED if i else d._CAPTURES)[cap.key] = cap
    d._prune_captures()
    assert len(d._STOPPED) == 10 and len(d._CAPTURES) == 1
    assert ("localhost", 1, "T29") in d._STOPPED


def test_replay_last_can_be_sent_from_another_tab(daemon, tab, server):
    t1, t2 = tab(f"{server}/index.html"), tab(f"{server}/page2.html")
    assert daemon.run("buffer", "start", t1)[1]["code"] == 0
    assert daemon.run("goto", t1, f"{server}/index.html?from=t1")[1]["code"] == 0
    _wait_buffer_count(daemon, t1)
    rep, resp = daemon.run("replay", "--last=1", t2)
    assert resp["code"] == 0 and rep["ok"] is True, resp
    daemon.run("buffer", "stop", t1)


def test_a_command_may_take_longer_than_the_client_used_to_allow(monkeypatch):
    """The client cut every command off after 30 s, whatever its own --timeout said."""
    from chromectl import daemon as d
    seen = {}

    @contextlib.contextmanager
    def dial(timeout=30):
        seen["timeout"] = timeout
        yield None

    monkeypatch.setattr(d, "_dial", dial)
    monkeypatch.setattr(d, "_send", lambda f, obj: None)
    monkeypatch.setattr(d, "_recv", lambda f: {"code": 0})
    assert d.route(["wait", "--timeout", "60s"]) == 0
    assert seen["timeout"] is None


def test_a_lost_answer_is_an_error_not_a_success(monkeypatch):
    from chromectl import cli
    from chromectl import daemon as d

    @contextlib.contextmanager
    def dial(timeout=30):
        yield None

    monkeypatch.setattr(d, "_dial", dial)
    monkeypatch.setattr(d, "_send", lambda f, obj: None)
    monkeypatch.setattr(d, "_recv", lambda f: None)
    with pytest.raises(cli.UserError) as e:
        d.route(["click", "--text", "Pay"])
    assert e.value.kind == "connection" and "may or may not" in str(e.value)


@pytest.fixture(scope="module")
def front_end(tmp_path_factory):
    """The native `chromectl`, with a `chromectl-py` next to it that only leaves a trace."""
    if not shutil.which("go"):
        pytest.skip("needs a Go toolchain")
    d = tmp_path_factory.mktemp("cx")
    src = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "client", "cx")
    p = subprocess.run(["go", "build", "-o", str(d / "chromectl"), "."], cwd=src,
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    (d / "chromectl-py").write_text('#!/bin/sh\necho "local $*"\n')
    (d / "chromectl-py").chmod(0o755)
    return d


def _front(front_end, env, *args, cwd=None):
    p = subprocess.run([str(front_end / "chromectl"), *map(str, args)], capture_output=True, text=True,
                       timeout=60, cwd=cwd, env=dict(env, PATH=f"{front_end}:/usr/bin:/bin"))
    return p.returncode, p.stdout, p.stderr


@pytest.mark.parametrize("command", ["--version", "doctor", "setup", "upgrade", "completion", "client"])
def test_front_end_never_asks_the_daemon_about_the_installation(front_end, short_tmp, command):
    """After an upgrade the old daemon still runs. It would answer with the old version, and
    does not know new commands; and `doctor` is what you run when the daemon hangs."""
    home = short_tmp / ".chromectl"
    home.mkdir(exist_ok=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
        srv.bind(str(home / "daemon.sock"))
        srv.listen(1)
        srv.settimeout(0.1)
        rc, out, _ = _front(front_end, dict(os.environ, HOME=str(short_tmp)), command)
        assert (rc, out) == (0, f"local {command}\n")
        with pytest.raises(TimeoutError):
            srv.accept()


def test_front_end_finds_the_python_cli_next_to_itself(front_end, short_tmp):
    """In the terminal that ran install.sh, ~/.chromectl/bin is not on PATH yet."""
    p = subprocess.run([str(front_end / "chromectl"), "list"], capture_output=True, text=True, timeout=60,
                       env={"HOME": str(short_tmp), "PATH": "/usr/bin:/bin"})
    assert (p.returncode, p.stdout) == (0, "local list\n"), p.stderr


def test_front_end_never_runs_an_accepted_command_twice(front_end, short_tmp):
    """The daemon dies after taking a click: a second click could buy the thing twice."""
    home = short_tmp / ".chromectl"
    home.mkdir(exist_ok=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(home / "daemon.sock"))
    srv.listen(1)
    got = []

    def serve():
        for _ in range(2):
            conn, _addr = srv.accept()
            f = conn.makefile("rwb")
            f.readline()
            f.write(b'{"ok": true}\n')
            f.flush()
            got.append(json.loads(f.readline()))
            f.close()
            conn.close()

    th = threading.Thread(target=serve, daemon=True)
    th.start()
    try:
        env = dict(os.environ, HOME=str(short_tmp))
        rc, out, err = _front(front_end, env, "click", "--text", "Pay", "--json", cwd=short_tmp)
        assert rc == 1 and json.loads(out)["error"]["kind"] == "connection", (out, err)
        rc, out, err = _front(front_end, env, "click", "--text", "Pay")
        assert rc == 1 and out == "" and "may or may not" in err, (out, err)
        assert got[0]["argv"] == ["click", "--text", "Pay", "--json"]
        assert os.path.samefile(got[0]["cwd"], short_tmp)
    finally:
        srv.close()


def test_front_end_uses_the_callers_directory_and_falls_back(front_end, daemon, page, tmp_path):
    with page("/index.html") as tid:
        rc, out, err = _front(front_end, daemon.env, "--port", daemon.chrome, "screenshot", tid,
                              "--out", "shot.png", "--json", cwd=tmp_path)
        assert rc == 0, (out, err)
        assert (tmp_path / "shot.png").read_bytes().startswith(b"\x89PNG")
        assert os.path.samefile(json.loads(out)["out"], tmp_path / "shot.png")
        rc, out, _ = _front(front_end, daemon.env, "--port", daemon.chrome, "pdf", tid, "--json", cwd=tmp_path)
        assert rc == 0 and list(tmp_path.glob("page-*.pdf")), out
        (tmp_path / "up.txt").write_text("x")
        rc, out, _ = _front(front_end, daemon.env, "--port", daemon.chrome, "watch", tid, cwd=tmp_path)
        assert rc == 0 and out.startswith("local "), out                 # not for the daemon
        rc, out, _ = _front(front_end, daemon.env, "replay", "--burp", "-", cwd=tmp_path)
        assert rc == 0 and out.startswith("local "), out                 # stdin is ours


def test_python_client_passes_directory_and_stdin_through(daemon, server, tmp_path, page):
    env = dict(daemon.env, PYTHONPATH=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    with page("/index.html") as tid:
        p = subprocess.run([sys.executable, "-m", "chromectl", "--daemon", "--port", str(daemon.chrome),
                            "html", tid, "--out", "page.html"], capture_output=True, text=True,
                           timeout=60, cwd=tmp_path, env=env)
        assert p.returncode == 0 and (tmp_path / "page.html").exists(), p.stdout + p.stderr
    host = server.split("//")[1]
    p = subprocess.run([sys.executable, "-m", "chromectl", "--daemon", "replay", "--burp", "-",
                        "--scheme", "http", "--json"], input=f"GET /index.html HTTP/1.1\nHost: {host}\n\n",
                       capture_output=True, text=True, timeout=60, cwd=tmp_path, env=env)
    assert p.returncode == 0 and json.loads(p.stdout)["ok"] is True, p.stdout + p.stderr
